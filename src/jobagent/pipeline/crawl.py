"""One crawl run (HLD §3, §5, §11): every active source fetched concurrently, isolated, then stored.

1. Prepare (DB): start a Run, sync the registry, read each source's known job ids. Commit, so the
   Run row exists even if the process dies.
2. Fetch (network): one asyncio task per source. Every exception (BlockedError, exhausted
   retries, timeout, a bug in one adapter) is caught inside its task, so one source never stops
   the others. Jobs yielded before a failure are kept.
3. Store (DB; companies.yaml sources one at a time, each in its own savepoint; startup boards in
   groups, see store_group): normalize, upsert, collect NEW job ids; failures go to dead_letter.
   Finally the per-source counts are saved on the Run row.
   The stored jobs are returned too (each flagged new or not) for the rule filter.

Staleness: a batch is `complete` (missing jobs get a missed run) only when the source returns
its whole listing in one search (full_listing) AND the fetch finished without error.

Startup boards (pipeline/startup_boards, optional): the boards board detection saved, fetched in
the same step (one worker per platform host, one shared time budget) and stored the same way. Their
outcomes are kept apart from the registry's (`startup_outcomes`), so the per-company table stays
readable; their crawl state (rotation, failures, stale, blocked) is recorded as they are stored.

Paged sources: each source's QueryLedger (which queries are backfilled) is loaded from the DB,
updated by the adapter during the search (even one cut short by a timeout) and saved in the
same savepoint as the jobs, so the ledger never claims pages that were not stored.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from jobagent.adapters import build_source
from jobagent.core.contracts import JobSource, QueryLedger
from jobagent.core.http import FetchError, PoliteClient
from jobagent.core.models import (
    Company,
    NormalizedJob,
    Platform,
    RawJob,
    SearchSpec,
    SourceConfig,
    SourceStatus,
    Tier,
)
from jobagent.core.timing import StepTimer
from jobagent.db import repo
from jobagent.db import startup_boards as board_store
from jobagent.db.startup_boards import StartupBoard
from jobagent.pipeline import startup_boards as boards_
from jobagent.pipeline.normalize import NormalizeStats, normalize_all, source_key

SOURCE_TIMEOUT = 120.0  # default seconds per source; SourceConfig.timeout_seconds overrides it
_MAX_ERROR = 300
STORE_PAUSE = 0.05  # storing blocks the event loop: let a YC page being fetched meanwhile finish

log = logging.getLogger(__name__)

BuildSource = Callable[[Company, SourceConfig, PoliteClient], JobSource]


@dataclass
class SourceOutcome:
    """What happened to one source in this run (counts only: safe for public logs)."""

    company_slug: str
    source: str  # source_key, e.g. "greenhouse:stripe"
    blocked: bool = False
    fetched: int = 0
    new: int = 0
    errors: int = 0
    capped_queries: int = 0  # queries that stopped at spec.max_pages (more jobs exist than we read)
    complete: bool = False
    stats: NormalizeStats = field(default_factory=NormalizeStats)

    def counts(self) -> dict[str, int]:
        if self.blocked:
            return {"blocked": 1}
        return {
            "fetched": self.fetched,
            "new": self.new,
            "errors": self.errors,
            "capped_queries": self.capped_queries,
            **self.stats.as_counts(),
        }


@dataclass(frozen=True)
class CrawledJob:
    job: NormalizedJob
    is_new: bool  # first seen in this run


@dataclass(frozen=True)
class CrawlResult:
    run_id: int
    outcomes: list[SourceOutcome]
    new_job_ids: frozenset[int]
    jobs: list[CrawledJob] = field(default_factory=list)  # every job stored this run, one per id
    # source_key -> the source that searched this run (get_details needs the same instance: Amazon
    # serves details from its last search). Valid only while the crawl's PoliteClient is open.
    sources: dict[str, JobSource] = field(default_factory=dict)
    startup_outcomes: list[SourceOutcome] = field(default_factory=list)
    startup: boards_.StartupReport | None = None  # None: startup boards were not crawled this run


@dataclass(frozen=True)
class StartupCrawl:
    """The startup boards to crawl this run (already capped, oldest-crawled first)."""

    boards: Sequence[StartupBoard]
    report: boards_.StartupReport  # total and bad_slugs filled in; the crawl adds the rest
    now: datetime
    retry_days: int
    budget_seconds: float = boards_.RUN_BUDGET


@dataclass(frozen=True)
class _Plan:
    company: Company
    config: SourceConfig
    source_id: int
    known: frozenset[str]
    ledger: QueryLedger


@dataclass(frozen=True)
class _Fetched:
    raws: list[RawJob]
    full_listing: bool
    error: str | None
    source: JobSource | None = None


async def crawl(
    session: Session,
    companies: Sequence[Company],
    specs: Mapping[Tier, SearchSpec],
    *,
    http: PoliteClient,
    build: BuildSource = build_source,
    source_timeout: float = SOURCE_TIMEOUT,
    startups: StartupCrawl | None = None,
    timer: StepTimer | None = None,
) -> CrawlResult:
    """Run one crawl. Commits as it goes (the Run row, each source or group of boards, the counts)."""
    timer = timer or StepTimer()
    started = timer.now()
    run_id = repo.start_run(session)
    source_ids = repo.sync_registry(session, companies)
    outcomes: list[SourceOutcome] = []
    fetchable: list[tuple[Company, SourceConfig, int]] = []
    for company in companies:
        for config in company.sources:
            if config.status is SourceStatus.BLOCKED:  # never fetched, no workarounds
                outcomes.append(SourceOutcome(company.slug, source_key(config), blocked=True))
                continue
            source_id = source_ids[(company.slug, config.platform.value, config.tenant)]
            fetchable.append((company, config, source_id))
    boards = [(b.company, b.config, b.source_id) for b in (startups.boards if startups else ())]
    ids = [source_id for _, _, source_id in fetchable + boards]
    known, backfilled = repo.known_job_ids_by_source(session, ids), repo.backfilled_by_source(session, ids)

    def plan_for(company: Company, config: SourceConfig, source_id: int) -> _Plan:
        ledger = QueryLedger(backfilled=backfilled[source_id])
        return _Plan(company, config, source_id, known[source_id], ledger)

    plans = [plan_for(*source) for source in fetchable]
    startup_plans = [plan_for(*board) for board in boards]
    session.commit()
    timer.add("crawl prepare", timer.now() - started)
    started = timer.now()

    registry_fetch = asyncio.gather(
        *(
            _fetch(plan, specs[plan.company.tier], http, build, plan.config.timeout_seconds or source_timeout)
            for plan in plans
        )
    )
    startup_fetch = fetch_startup_boards(
        startup_plans,
        specs[Tier.T1_STARTUP],
        http,
        build,
        budget_seconds=startups.budget_seconds if startups else 0.0,
        source_timeout=source_timeout,
    )
    fetched, startup_fetched = await asyncio.gather(registry_fetch, startup_fetch)
    timer.add("crawl fetch", timer.now() - started)
    started = timer.now()

    new_ids: set[int] = set()
    jobs: list[CrawledJob] = []
    sources: dict[str, JobSource] = {}
    for plan, result in zip(plans, fetched, strict=True):
        stored = _store(session, run_id, plan, result)
        session.commit()
        new_ids |= stored.new_job_ids
        outcomes.append(stored.outcome)
        jobs += stored.jobs
        if result.source is not None and result.error is None:
            sources[source_key(plan.config)] = result.source
        await asyncio.sleep(STORE_PAUSE)

    startup_outcomes: list[SourceOutcome] = []
    if startups is not None:
        for group in in_groups(startup_fetched, lambda f: f[0].company.slug, alone=_stored_alone):
            for (plan, _, result), stored in _store_startups(session, run_id, group, startups):
                new_ids |= stored.new_job_ids
                startup_outcomes.append(stored.outcome)
                jobs += stored.jobs
                if result is not None and result.source is not None and result.error is None:
                    sources[source_key(plan.config)] = result.source
            await asyncio.sleep(STORE_PAUSE)

    counts = {o.source: o.counts() for o in outcomes + startup_outcomes}
    repo.finish_run(session, run_id, counts)
    session.commit()
    timer.add("crawl store", timer.now() - started)
    return CrawlResult(
        run_id=run_id,
        outcomes=outcomes,
        new_job_ids=frozenset(new_ids),
        jobs=jobs,
        sources=sources,
        startup_outcomes=startup_outcomes,
        startup=startups.report if startups else None,
    )


StartupFetched = tuple[_Plan, str, "_Fetched | None"]


async def fetch_startup_boards(
    plans: Sequence[_Plan],
    spec: SearchSpec,
    http: PoliteClient,
    build: BuildSource,
    *,
    budget_seconds: float,
    source_timeout: float = SOURCE_TIMEOUT,
    clock: Callable[[], float] = time.monotonic,
) -> list[StartupFetched]:
    """(plan, kind, fetched) per plan, in plan order. One worker per platform host goes through its
    boards in order; past the budget a board is WAITING, after a block on its host HOST_STOPPED
    (neither fetched: result None)."""
    deadline = clock() + budget_seconds
    results: dict[int, tuple[str, _Fetched | None]] = {}
    queues: dict[str, list[_Plan]] = {}
    for plan in plans:
        queues.setdefault(plan.config.platform.value, []).append(plan)

    async def worker(queue: Sequence[_Plan]) -> None:
        stopped = False
        for plan in queue:
            left = deadline - clock()
            if stopped:
                results[plan.source_id] = (boards_.HOST_STOPPED, None)
            elif left <= 0:
                results[plan.source_id] = (boards_.WAITING, None)
            else:
                kind, fetched = await _fetch_board(plan, spec, http, build, min(source_timeout, left))
                results[plan.source_id] = (kind, fetched)
                stopped = kind == boards_.BLOCKED

    await asyncio.gather(*(worker(queue) for queue in queues.values()))
    return [(plan, *results[plan.source_id]) for plan in plans]


async def preview_startup_boards(
    boards: Sequence[StartupBoard],
    spec: SearchSpec,
    http: PoliteClient,
    build: BuildSource = build_source,
    *,
    budget_seconds: float = boards_.RUN_BUDGET,
) -> list[StartupFetched]:
    """Fetch boards for a dry run: no stored state read (known ids, ledgers), nothing written."""
    plans = [_Plan(b.company, b.config, b.source_id, frozenset(), QueryLedger()) for b in boards]
    return await fetch_startup_boards(plans, spec, http, build, budget_seconds=budget_seconds)


async def _fetch_board(
    plan: _Plan, spec: SearchSpec, http: PoliteClient, build: BuildSource, seconds: float
) -> tuple[str, _Fetched]:
    raws: list[RawJob] = []
    try:
        source = build(plan.company, plan.config, http)
        async with asyncio.timeout(seconds):
            async for job in source.search(spec, plan.known, plan.ledger):
                raws.append(job)
    except Exception as exc:  # isolation: one board must never stop the others
        return boards_.classify(exc), _Fetched(raws, full_listing=False, error=describe_error(exc))
    if boards_.other_company(plan.config.platform, raws, plan.company, plan.config.tenant):
        return boards_.MISMATCH, _Fetched(
            [], full_listing=False, error="mismatch: board lists another company"
        )
    return boards_.OK, _Fetched(raws, full_listing=source.full_listing, error=None, source=source)


def _stored_alone(fetched: StartupFetched) -> bool:
    """Not a listing to store: not reached, gone, blocked or another company's board."""
    _, kind, _ = fetched
    return kind not in (boards_.OK, boards_.TRANSIENT)


def _store_startups(
    session: Session, run_id: int, group: Sequence[StartupFetched], startups: StartupCrawl
) -> "list[tuple[StartupFetched, _Stored]]":
    """Store one group of startup boards (in_groups) with their crawl state, and commit. Boards not
    fetched this run are left out."""
    report = startups.report
    alone = _stored_alone(group[0])
    for _, kind, result in group:
        report.kinds[kind] += 1
        if result is not None:
            report.selected += 1
            report.jobs += 0 if alone else len(result.raws)
            report.empty += kind == boards_.OK and not result.raws
    if alone:
        plan, kind, result = group[0]
        if result is None:
            return []
        failed = _record_unusable(session, run_id, plan, kind, result, startups)
        session.commit()
        return [(group[0], failed)]
    listings = [
        Listing(plan, result, ok=kind == boards_.OK) for plan, kind, result in group if result is not None
    ]
    done = store_group(session, run_id, listings, startups.now)
    report.one_by_one += done.one_by_one
    return list(zip(group, done.stored, strict=True))


def _record_unusable(
    session: Session, run_id: int, plan: _Plan, kind: str, result: "_Fetched", startups: StartupCrawl
) -> "_Stored":
    """A board that is gone, blocked or another company's: a dead letter and its crawl state, no jobs."""
    report = startups.report
    board = StartupBoard(plan.company, plan.config, plan.source_id)
    error = result.error or kind
    with session.begin_nested():
        repo.record_dead_letter(session, run_id=run_id, source_id=plan.source_id, error=error)
    if kind == boards_.BLOCKED:
        board_store.record_blocked(session, board, startups.now, retry_days=startups.retry_days, error=error)
    else:  # gone or another company
        went_stale = board_store.record_failure(
            session, board, startups.now, retry_days=startups.retry_days, error=error
        )
        report.went_stale += went_stale
    outcome = SourceOutcome(
        plan.company.slug, source_key(plan.config), blocked=kind == boards_.BLOCKED, errors=1
    )
    return _Stored(outcome, set(), [])


async def _fetch(
    plan: _Plan, spec: SearchSpec, http: PoliteClient, build: BuildSource, seconds: float
) -> _Fetched:
    raws: list[RawJob] = []
    try:
        source = build(plan.company, plan.config, http)
        async with asyncio.timeout(seconds):
            async for job in source.search(spec, plan.known, plan.ledger):
                raws.append(job)
    except Exception as exc:  # isolation: one source must never stop the run
        return _Fetched(raws, full_listing=False, error=describe_error(exc))
    return _Fetched(raws, full_listing=source.full_listing, error=None, source=source)


@dataclass(frozen=True)
class _Stored:
    outcome: SourceOutcome
    new_job_ids: AbstractSet[int]
    jobs: list[CrawledJob]


def _store(session: Session, run_id: int, plan: _Plan, result: _Fetched) -> _Stored:
    key = source_key(plan.config)
    complete = result.error is None and result.full_listing
    ledger = plan.ledger
    outcome = SourceOutcome(
        plan.company.slug, key, fetched=len(result.raws), complete=complete, capped_queries=len(ledger.capped)
    )
    if ledger.capped:
        log.warning("%s: %d queries hit max_pages", key, len(ledger.capped))  # counts only
    new: set[int] = set()
    stored: list[CrawledJob] = []
    errors = [result.error] if result.error else []
    try:
        with session.begin_nested():
            jobs, outcome.stats = normalize_all(result.raws, source=key)
            sample: dict[str, Any] | None = result.raws[0].raw if result.raws else None
            new = repo.upsert_jobs(
                session,
                run_id=run_id,
                source_id=plan.source_id,
                jobs=jobs,
                complete=complete,
                raw_sample=sample,
                keep_posted_at=plan.config.platform is Platform.YC,  # YC dates are "N days" ago
            )
            repo.mark_first_crawl(session, plan.source_id, run_id)
            if ledger.started:  # paged source: save which queries are now backfilled
                repo.save_backfilled(session, plan.source_id, ledger.updated_backfilled())
        stored = _crawled(jobs, plan.known)
    except Exception as exc:  # a storage failure is one source's error, not the run's
        new = set()
        stored = []
        errors.append(f"store: {describe_error(exc)}")
    for error in errors:
        with session.begin_nested():
            repo.record_dead_letter(session, run_id=run_id, source_id=plan.source_id, error=error)
    outcome.new = len(new)
    outcome.errors = len(errors)
    return _Stored(outcome, new, stored)


# --- storing many small sources together ---------------------------------------------------------

STORE_GROUP = 25  # sources per transaction: one at a time, each source costs about 11 round trips


@dataclass(frozen=True)
class Listing:
    """One source's fetch, to be stored with others (store_group). ok: the source answered (its failure
    count resets); False: a transient error, the jobs read before it are kept."""

    plan: _Plan
    result: _Fetched
    ok: bool


@dataclass(frozen=True)
class GroupStored:
    stored: list[_Stored]  # one per listing, in order
    one_by_one: bool  # the group failed together, so its sources were stored one at a time


def in_groups[T](
    items: Sequence[T], company: Callable[[T], str], alone: Callable[[T], bool], size: int = STORE_GROUP
) -> Iterator[list[T]]:
    """The items in order, in groups of up to `size`. A company is at most once in a group (its boards are
    stored one after the other, as listed); an item that must be handled `alone` is a group of one."""
    group: list[T] = []
    companies: set[str] = set()
    for item in items:
        if group and (alone(item) or len(group) >= size or company(item) in companies):
            yield group
            group, companies = [], set()
        if alone(item):
            yield [item]
            continue
        group.append(item)
        companies.add(company(item))
    if group:
        yield group


def store_group(session: Session, run_id: int, listings: Sequence[Listing], now: datetime) -> GroupStored:
    """Store the listings in one transaction and commit: the same rows as _store plus the crawl state for
    each. If anything fails, nothing of the group is kept and each source is stored on its own (_store), so
    one bad source still costs only itself. (If the connection drops just after the commit, the group is
    stored twice: harmless for jobs, one extra missed run and dead letter.)"""
    try:
        stored = _store_together(session, run_id, listings, now)
        session.commit()
        return GroupStored(stored, one_by_one=False)
    except Exception as exc:
        session.rollback()
        log.warning("store: a group of %d sources failed (%s)", len(listings), type(exc).__name__)
    stored = []
    for item in listings:
        stored.append(_store(session, run_id, item.plan, item.result))
        board_store.record_crawled(session, item.plan.source_id, now, ok=item.ok)
        session.commit()
    return GroupStored(stored, one_by_one=True)


def _store_together(
    session: Session, run_id: int, listings: Sequence[Listing], now: datetime
) -> list[_Stored]:
    if any(item.plan.ledger.started for item in listings):
        raise ValueError("paged sources are stored one by one (their ledger)")
    company_ids = repo.company_ids_of(session, [item.plan.source_id for item in listings])
    batches: list[repo.JobBatch] = []
    normalized: list[tuple[list[NormalizedJob], NormalizeStats]] = []
    for item in listings:
        plan, result = item.plan, item.result
        jobs, stats = normalize_all(result.raws, source=source_key(plan.config))
        normalized.append((jobs, stats))
        batches.append(
            repo.JobBatch(
                source_id=plan.source_id,
                company_id=company_ids[plan.source_id],
                jobs=jobs,
                complete=result.error is None and result.full_listing,
                ok=item.ok,
                raw_sample=result.raws[0].raw if result.raws else None,
            )
        )
    platforms = {item.plan.config.platform is Platform.YC for item in listings}
    if len(platforms) != 1:
        raise ValueError("YC pages and boards are stored in separate groups")
    new = repo.upsert_job_batches(
        session,
        run_id=run_id,
        batches=batches,
        crawled_at=now,
        keep_posted_at=platforms == {True},  # YC dates are "N days" ago
    )
    out: list[_Stored] = []
    for item, batch, (jobs, stats) in zip(listings, batches, normalized, strict=True):
        plan, error = item.plan, item.result.error
        if error:
            repo.record_dead_letter(session, run_id=run_id, source_id=plan.source_id, error=error)
        outcome = SourceOutcome(
            plan.company.slug,
            source_key(plan.config),
            fetched=len(item.result.raws),
            new=len(new[plan.source_id]),
            errors=1 if error else 0,
            complete=batch.complete,
            stats=stats,
        )
        out.append(_Stored(outcome, new[plan.source_id], _crawled(jobs, plan.known)))
    return out


def listing(
    *,
    company: Company,
    config: SourceConfig,
    source_id: int,
    known: frozenset[str],
    raws: list[RawJob],
    full_listing: bool,
    error: str | None,
) -> Listing:
    """A source fetched outside the crawl (the YC jobs step), for store_group."""
    plan = _Plan(company, config, source_id, known, QueryLedger())
    return Listing(plan, _Fetched(raws, full_listing=full_listing, error=error), ok=error is None)


@dataclass(frozen=True)
class StoredListing:
    outcome: SourceOutcome
    new_job_ids: AbstractSet[int]
    jobs: list[CrawledJob]


def store_listing(
    session: Session,
    run_id: int,
    *,
    company: Company,
    config: SourceConfig,
    source_id: int,
    known: frozenset[str],
    raws: list[RawJob],
    full_listing: bool,
    error: str | None,
) -> StoredListing:
    """Store one source's fetch outside the crawl (the YC jobs step): the same normalize, upsert,
    first-crawl marker and dead letters as a crawled source."""
    plan = _Plan(company, config, source_id, known, QueryLedger())
    stored = _store(session, run_id, plan, _Fetched(raws, full_listing=full_listing, error=error))
    return StoredListing(stored.outcome, stored.new_job_ids, stored.jobs)


def _crawled(jobs: Sequence[NormalizedJob], known: AbstractSet[str]) -> list[CrawledJob]:
    """One per source job id, first wins (as in upsert_jobs): Amazon queries can overlap."""
    seen: set[str] = set()
    out: list[CrawledJob] = []
    for job in jobs:
        if job.source_job_id not in seen:
            seen.add(job.source_job_id)
            out.append(CrawledJob(job, is_new=job.source_job_id not in known))
    return out


def describe_error(exc: BaseException) -> str:
    """Error text for dead_letter: the error type, plus field names for a validation error. Never the
    message of an arbitrary exception, which can quote the data (a job title, a URL). FetchError
    messages are built from host and status only, so they are kept."""
    name = type(exc).__name__
    if isinstance(exc, TimeoutError):
        return f"{name}: source took too long"
    if isinstance(exc, FetchError):
        return f"{name}: {exc}"[:_MAX_ERROR]
    if isinstance(exc, ValidationError):
        fields = sorted({".".join(map(str, e["loc"])) or "model" for e in exc.errors()})
        return f"{name}: invalid {', '.join(fields)}"[:_MAX_ERROR]
    return name
