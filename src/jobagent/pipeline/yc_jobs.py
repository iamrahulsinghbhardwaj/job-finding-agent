"""YC job pages (HLD §5, Brick 27): every hiring startup's ycombinator.com/companies/<slug>/jobs page.

Which: confirmed Tier 1 Startups with is_hiring = true outside companies.yaml (db/yc_jobs.targets).
At most MAX_PAGES_PER_RUN list pages a run, inside RUN_BUDGET seconds, in this order (`order`):
companies not fetched in the last FRESH hours first; within them companies without a board of their
own first (YC is their only listing), then oldest-fetched first (never fetched first). With two runs a
day (160 pages) the no-board companies (294 on 26 Dec 2026) are read about every two days and the 97 with
a board in between, within about a week. Companies not reached wait and are first in line next run.

How: every page is on one host, so one worker reads them one after another (PoliteClient spaces them
>= 1 s apart). robots.txt is read once per run first; a path it disallows is never fetched. The YC
step runs while the crawl runs (another host) and is stored after it, so board jobs exist when the
duplicate merge (pipeline/dedupe.merge_yc_duplicates) runs.

Job pages: the list has no description. For a NEW job (not stored before) that passes the rule
filter and duplicates no board job, the job page is fetched (YcJobsSource.get_details), at most
MAX_DETAILS_PER_RUN a run and only inside the same budget. Others are ranked on their title.

Per company:
- ok (no jobs included): stored as any source (full listing: missing jobs get a missed run).
- gone (404/410): 3 runs in a row stop the page until the company's is_hiring changes.
- blocked (403, challenge page, login wall): the whole host stops for the rest of the run; the next
  run tries again. 3 runs in a row with the host blocked put a warning in the digest. No workarounds.
- transient (timeout, 5xx, an unexpected page): tried; nothing else changes.
"""

import asyncio
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from jobagent.adapters.yc_jobs import ROBOTS_URL, DetailBudget, YcJobsSource, jobs_path
from jobagent.core.clock import aware
from jobagent.core.http import BlockedError, FetchError, PoliteClient
from jobagent.core.models import RawJob, SearchSpec
from jobagent.core.robots import robots_allows
from jobagent.db import repo
from jobagent.db import yc_jobs as store
from jobagent.db.ingest_runs import BLOCKED as HOST_BLOCKED
from jobagent.db.ingest_runs import FAILED as HOST_FAILED
from jobagent.db.ingest_runs import OK as HOST_OK
from jobagent.db.yc_jobs import YcTarget
from jobagent.pipeline.crawl import CrawledJob, describe_error, in_groups, listing, store_group
from jobagent.pipeline.dedupe import DedupeKey, dedupe_key
from jobagent.pipeline.filter import passes
from jobagent.pipeline.normalize import normalize, source_key

MAX_PAGES_PER_RUN = 80  # 58-78 were read while slow storing cut the step short; see HLD §5
MAX_DETAILS_PER_RUN = 20
RUN_BUDGET = 240.0  # seconds for every YC page of a run (list and job pages), inside the 20-minute job
FRESH = timedelta(hours=48)
GONE_STATUSES = frozenset({404, 410})

OK = "ok"
GONE = "gone"
BLOCKED = "blocked"
TRANSIENT = "transient"
DISALLOWED = "disallowed"  # robots.txt disallows the page: never fetched
WAITING = "waiting"  # not reached: the run budget ran out
HOST_STOPPED = "host_stopped"  # not fetched: the host blocked an earlier page this run
KINDS = (OK, GONE, BLOCKED, TRANSIENT, DISALLOWED, WAITING, HOST_STOPPED)
FETCHED = (OK, GONE, BLOCKED, TRANSIENT)


@dataclass(frozen=True)
class YcFetched:
    target: YcTarget
    kind: str
    raws: list[RawJob] = field(default_factory=list[RawJob])
    error: str | None = None


@dataclass
class YcFetch:
    """The YC step's network part: per target, and what robots.txt / the host said."""

    results: list[YcFetched]
    host: str  # HOST_OK, HOST_BLOCKED or HOST_FAILED (robots.txt unreachable)
    error: str | None = None  # type and host only
    details: int = 0  # job pages read


@dataclass
class YcReport:
    """Counts only (safe for public logs)."""

    total: int = 0  # hiring startups whose YC page may be fetched
    kinds: Counter[str] = field(default_factory=Counter[str])
    jobs: int = 0
    new: int = 0
    details: int = 0
    went_stale: int = 0
    merged: int = 0
    one_by_one: int = 0  # groups that failed together and were stored one company at a time
    bad_slugs: int = 0
    host: str = HOST_OK
    skip: str | None = None

    @property
    def fetched(self) -> int:
        return sum(self.kinds[k] for k in FETCHED)

    def summary(self) -> str:
        if self.skip:
            return self.skip
        parts = [f"{k} {self.kinds[k]}" for k in (OK, GONE, TRANSIENT, BLOCKED, DISALLOWED) if self.kinds[k]]
        line = f"yc jobs: fetched {self.fetched} of {self.total} ({', '.join(parts) or '-'}); "
        line += f"{self.jobs} jobs, {self.new} new, {self.details} job pages"
        if self.merged:
            line += f"; {self.merged} merged into board jobs"
        if self.went_stale:
            line += f"; {self.went_stale} pages stopped (404 x{store.GONE_AFTER})"
        line += f"; {self.total - self.fetched} waiting"
        if self.one_by_one:
            line += f"; {self.one_by_one} groups stored one by one"
        if self.host == HOST_BLOCKED:
            line += "; host blocked"
        elif self.host == HOST_FAILED:
            line += "; robots.txt unreachable"
        return line + (f"; {self.bad_slugs} bad slugs" if self.bad_slugs else "")


def order(targets: Sequence[YcTarget], now: datetime) -> list[YcTarget]:
    """Not fetched within FRESH first; then no board before board; then oldest-fetched first."""

    def key(t: YcTarget) -> tuple[bool, bool, datetime, int]:
        last = aware(t.last_fetched_at) if t.last_fetched_at is not None else None
        fresh = last is not None and now - last < FRESH
        return (fresh, t.has_board, last or datetime.min.replace(tzinfo=now.tzinfo), t.company_id)

    return sorted(targets, key=key)


def classify(exc: BaseException) -> str:
    if isinstance(exc, BlockedError):
        return BLOCKED
    if isinstance(exc, FetchError) and exc.status in GONE_STATUSES:
        return GONE
    return TRANSIENT


async def fetch(
    targets: Sequence[YcTarget],
    spec: SearchSpec,
    http: PoliteClient,
    *,
    budget_seconds: float = RUN_BUDGET,
    max_details: int = MAX_DETAILS_PER_RUN,
    known: Mapping[int, AbstractSet[str]] | None = None,
    board_keys: Mapping[int, AbstractSet[DedupeKey]] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> YcFetch:
    """robots.txt, then each target's page in order (one at a time), with job pages for new filter
    survivors. Past the budget a target is WAITING; after a block, HOST_STOPPED. Never raises."""
    deadline = clock() + budget_seconds
    try:
        robots = await http.get_text(ROBOTS_URL)
    except BlockedError as exc:
        return YcFetch([YcFetched(t, HOST_STOPPED) for t in targets], HOST_BLOCKED, describe_error(exc))
    except Exception as exc:  # unreachable robots.txt: fetch nothing (we never guess what it says)
        return YcFetch([YcFetched(t, WAITING) for t in targets], HOST_FAILED, describe_error(exc))
    budget = DetailBudget(max_details, deadline, clock)
    results: list[YcFetched] = []
    host, error = HOST_OK, None
    for target in targets:
        left = deadline - clock()
        if host == HOST_BLOCKED:
            results.append(YcFetched(target, HOST_STOPPED))
        elif left <= 0:
            results.append(YcFetched(target, WAITING))
        elif not robots_allows(robots, jobs_path(target.company.slug)):
            results.append(YcFetched(target, DISALLOWED))
            host, error = HOST_BLOCKED, "robots.txt disallows YC job pages"
        else:
            result, blocked = await _one(target, spec, http, left, budget, robots, known, board_keys)
            results.append(result)
            if blocked:
                host, error = HOST_BLOCKED, result.error or "blocked"
    return YcFetch(results, host, error, budget.used)


async def _one(
    target: YcTarget,
    spec: SearchSpec,
    http: PoliteClient,
    seconds: float,
    budget: DetailBudget,
    robots: str,
    known: Mapping[int, AbstractSet[str]] | None,
    board_keys: Mapping[int, AbstractSet[DedupeKey]] | None,
) -> tuple[YcFetched, bool]:
    """One company's list page, then its job pages. (result, the host blocked us)."""
    config = target.company.sources[0]
    source = YcJobsSource(target.company, config, http, details=budget)
    seen = (known or {}).get(target.company_id, frozenset())
    try:
        async with asyncio.timeout(seconds):
            raws = [job async for job in source.search(spec, seen)]
    except Exception as exc:  # isolation: one page never stops the others
        kind = classify(exc)
        return YcFetched(target, kind, error=describe_error(exc)), kind == BLOCKED
    if known is None:  # dry run: no job pages
        return YcFetched(target, OK, raws), False
    boards = (board_keys or {}).get(target.company_id, frozenset())
    out: list[RawJob] = []
    blocked: str | None = None
    for raw in raws:
        if blocked is None and _wants_page(raw, target, seen, boards, robots, budget):
            try:
                async with asyncio.timeout(max(budget.deadline - budget.clock(), 0.001)):
                    detail = await source.get_details(raw.source_job_id)
                raw = raw.model_copy(
                    update={
                        "has_description": bool(detail.description_text),
                        "description_text": detail.description_text,
                        "min_yoe": detail.min_yoe,
                        "max_yoe": detail.max_yoe,
                    }
                )
            except BlockedError as exc:
                blocked = describe_error(exc)
            except Exception:  # one job page never stops the company: the job is ranked on its title
                pass
        out.append(raw)
    return YcFetched(target, OK, out, error=blocked), blocked is not None


def _wants_page(
    raw: RawJob,
    target: YcTarget,
    seen: AbstractSet[str],
    boards: AbstractSet[DedupeKey],
    robots: str,
    budget: DetailBudget,
) -> bool:
    """A new job that passes the filter, duplicates no board job, and robots.txt allows; budget left."""
    if raw.source_job_id in seen or budget.remaining <= 0 or budget.clock() >= budget.deadline:
        return False
    job = normalize(raw, source=source_key(target.company.sources[0]))
    if dedupe_key(job) in boards or not passes(job, target.company)[0]:
        return False
    return robots_allows(robots, urlsplit(str(raw.url)).path)


@dataclass(frozen=True)
class YcStored:
    new_job_ids: frozenset[int]
    jobs: list[CrawledJob]


def store_all(session: Session, run_id: int, fetched: YcFetch, now: datetime, report: YcReport) -> YcStored:
    """Store every fetched page and its state, and the host's status. Commits per group of companies."""
    new: set[int] = set()
    jobs: list[CrawledJob] = []
    report.host = fetched.host
    report.details = fetched.details
    for result in fetched.results:
        report.kinds[result.kind] += 1
    pages = [(r.target, r.target.source_id, r) for r in fetched.results if r.kind in FETCHED]
    pages = [(target, source_id, r) for target, source_id, r in pages if source_id is not None]
    known = repo.known_job_ids_by_source(session, [source_id for _, source_id, _ in pages])
    groups = in_groups(pages, lambda p: p[0].company.slug, alone=lambda p: p[2].kind not in (OK, TRANSIENT))
    for group in groups:
        _, source_id, result = group[0]
        if result.kind in (OK, TRANSIENT):
            listings = [
                listing(
                    company=t.company,
                    config=t.company.sources[0],
                    source_id=i,
                    known=known[i],
                    raws=r.raws,
                    full_listing=r.kind == OK,
                    error=(r.error or r.kind) if r.kind == TRANSIENT else None,
                )
                for t, i, r in group
            ]
            done = store_group(session, run_id, listings, now)
            report.one_by_one += done.one_by_one
            report.jobs += sum(len(r.raws) for _, _, r in group)
            for stored in done.stored:
                new |= stored.new_job_ids
                jobs += stored.jobs
            continue
        with session.begin_nested():
            error = result.error or result.kind
            repo.record_dead_letter(session, run_id=run_id, source_id=source_id, error=error)
        if result.kind == GONE:
            report.went_stale += store.record_gone(session, source_id, now)
        else:
            store.record_transient(session, source_id, now)
        session.commit()
    counts = {k: report.kinds[k] for k in KINDS if report.kinds[k]} | {"jobs": report.jobs}
    store.record_host(session, fetched.host, counts, fetched.error)
    session.commit()
    report.new = len(new)
    return YcStored(frozenset(new), jobs)
