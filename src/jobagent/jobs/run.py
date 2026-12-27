"""Run entry point.

    python -m jobagent.jobs.run --check-settings    # settings check only (names, never values)
    python -m jobagent.jobs.run --dry-run           # full run; write out/digest.html, send nothing
    python -m jobagent.jobs.run                     # full run; sends the digest (Gmail)
    python -m jobagent.jobs.run --company amazon    # crawl a subset (repeatable)

Crawl (fetch, normalize, store, count new jobs), the rule filter over every job fetched this run
(counts per company, top rejection reasons), then the LLM ranker over filter survivors that have
no LLM ranking for the current effective profile. Ranking needs OPENAI_API_KEY, RANK_MODEL,
PROFILE_MODEL and CV_BLOB_SAS_URL; without them it is skipped. Locally it prints the top jobs;
under CI (Actions logs are public) only counts. After ranking, the take-your-shot suggester
(pipeline/suggest: computed on the day's first run, IST, reused on the second; its own token budget,
SUGGEST_TOKEN_BUDGET; only when SUGGEST_ENABLED is true; a failure is a summary line, never a
stopped run). Then the digest
(digest/select, digest/render) is written to out/digest.html and, unless --dry-run, sent once
through Gmail (digest/send: record, send, mark; an interrupted send is reconciled first).
Startups worth a cold email (digest/startups: Hot signals, and Take your shot while SUGGEST_ENABLED)
are part of the digest. No new job and no such startup -> no email, unless AI ranking
failed: that is one warning a day (db/rank_warning), with or without jobs.

A full sending run starts with my reply commands (pipeline/commands: read from the bot inbox, applied once);
their results open the next digest. A failure there is a summary line, never a stopped run.
"""

import argparse
import asyncio
import logging
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI
from sqlalchemy.orm import Session

from jobagent.adapters.email_alerts import AlertInbox, GmailAlertInbox
from jobagent.core import healthcheck
from jobagent.core.ci import in_ci
from jobagent.core.clock import now_utc
from jobagent.core.http import FetchError, PoliteClient
from jobagent.core.llm import LlmError, LlmLedger
from jobagent.core.models import (
    BoardDetectConfig,
    Company,
    NormalizedJob,
    SearchSpec,
    Tier,
    YcDirectoryConfig,
)
from jobagent.core.registry import (
    RegistryError,
    load_board_detect,
    load_registry,
    load_search_specs,
    load_yc_directory,
)
from jobagent.core.settings import Settings
from jobagent.core.timing import StepTimer
from jobagent.core.tokens import Tokenizer, TokenizerError, ensure_encoding_file, load_tokenizer
from jobagent.db import backups, board_health, rank_warning, repo, run_times
from jobagent.db import commands as command_store
from jobagent.db import startup_boards as board_store
from jobagent.db import yc_jobs as yc_store
from jobagent.db.rank_warning import RankFailures
from jobagent.db.session import make_engine
from jobagent.digest.footer import footer_text
from jobagent.digest.gmail import GmailMailer, Mailer, gmail_service, missing_gmail_settings
from jobagent.digest.render import write_digest
from jobagent.digest.replies import reply_block
from jobagent.digest.select import Digest, ReplyBlock, build_digest, select_digest
from jobagent.digest.send import deliver, reconcile
from jobagent.digest.startups import StartupLines, startup_lines
from jobagent.ingest.yc_directory import ingest_if_due
from jobagent.pipeline import startup_boards as startup_boards_
from jobagent.pipeline import yc_jobs as yc_jobs_
from jobagent.pipeline.board_detect import run_detection
from jobagent.pipeline.commands import read_replies
from jobagent.pipeline.crawl import CrawlResult, SourceOutcome, StartupCrawl, crawl
from jobagent.pipeline.dedupe import DedupeKey, merge_yc_duplicates, stored_key
from jobagent.pipeline.filter import FilterReport, filter_jobs
from jobagent.pipeline.normalize import NormalizeStats
from jobagent.pipeline.profile import CvError, OverridesError, ProfileError, ProfileSync, ensure_profile
from jobagent.pipeline.rank import DEFAULT_TOKEN_BUDGET, RankRun, hold_unranked, rank_survivors
from jobagent.pipeline.signals import detect as detect_signals
from jobagent.pipeline.suggest import DEFAULT_TOKEN_BUDGET as SUGGEST_TOKEN_BUDGET
from jobagent.pipeline.suggest import suggest_today

log = logging.getLogger(__name__)

COLUMNS = ("company", "sources", "fetched", "new", "errors", "unknown_loc")
FILTER_COLUMNS = ("company", "jobs", "passed", "passed_new")
TOP_REASONS = 10
TOP_JOBS = 10
RANK_SETTINGS = ("openai_api_key", "rank_model", "profile_model", "cv_blob_sas_url")
RANK_ERRORS = (CvError, OverridesError, ProfileError, FetchError, LlmError, TokenizerError)
RANK_OPTIONS = {"reasoning_effort": "low"}
SUGGEST_OFF = "suggest: disabled (SUGGEST_ENABLED is off)"


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.run", description="Run the job agent.")
    parser.add_argument(
        "--check-settings",
        action="store_true",
        help="Load settings, report which are present (names only) and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Full run, but write the digest to out/digest.html instead of sending it.",
    )
    parser.add_argument("--path", type=Path, default=Path("companies.yaml"), help="registry file")
    parser.add_argument(
        "--company", action="append", default=[], help="only crawl this company slug (repeatable)"
    )
    return parser.parse_args(argv)


def _report_settings(settings: Settings) -> None:
    present = settings.present_settings()
    for name, is_set in present.items():
        print(f"{name}: {'present' if is_set else 'missing'}")
    print(f"{sum(present.values())}/{len(present)} settings present")


@dataclass
class CompanyRow:
    company: str
    sources: int = 0
    blocked: int = 0
    fetched: int = 0
    new: int = 0
    errors: int = 0
    unknown_location: int = 0

    def cells(self) -> tuple[str, ...]:
        sources = f"{self.sources}" + (f" (+{self.blocked} blocked)" if self.blocked else "")
        numbers = (self.fetched, self.new, self.errors, self.unknown_location)
        return (self.company, sources, *(f"{n:,}" for n in numbers))


def company_rows(outcomes: Sequence[SourceOutcome]) -> list[CompanyRow]:
    """One row per company, in registry order (outcomes are grouped by company slug)."""
    rows: dict[str, CompanyRow] = {}
    for outcome in outcomes:
        row = rows.setdefault(outcome.company_slug, CompanyRow(outcome.company_slug))
        if outcome.blocked:
            row.blocked += 1
            continue
        row.sources += 1
        row.fetched += outcome.fetched
        row.new += outcome.new
        row.errors += outcome.errors
        row.unknown_location += outcome.stats.unknown_location
    return list(rows.values())


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    table = [tuple(header), *(tuple(row) for row in rows)]
    widths = [max(len(cell) for cell in column) for column in zip(*table, strict=True)]
    lines = [
        "  ".join(cell.ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip() for line in table
    ]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return lines


def format_summary(result: CrawlResult, signals: str | None = None) -> str:
    """The crawl table and the run line, then the signals line when the step ran."""
    lines = _table(COLUMNS, [row.cells() for row in company_rows(result.outcomes)])

    fetched = [o for o in result.outcomes if not o.blocked]
    stats = sum((o.stats for o in fetched), NormalizeStats())
    blocked = len(result.outcomes) - len(fetched)
    lines += [
        "",
        f"run {result.run_id}: {len(fetched)} sources fetched, {blocked} blocked, "
        f"{sum(o.fetched for o in fetched):,} jobs, {len(result.new_job_ids):,} new, "
        f"{sum(o.errors for o in fetched)} errors, "
        f"{stats.unknown_share:.1%} unknown location",
    ]
    if signals:
        lines.append(signals)
    return "\n".join(lines)


def filter_run(
    result: CrawlResult, companies: Sequence[Company]
) -> tuple[list[NormalizedJob], FilterReport, Counter[str]]:
    """The rule filter over every job stored this run: survivors, the report, and survivors first
    seen this run per company."""
    by_slug = {company.slug: company for company in companies}
    kept, report = filter_jobs((crawled.job for crawled in result.jobs), by_slug)
    new = {(c.job.source, c.job.source_job_id) for c in result.jobs if c.is_new}
    passed_new = Counter(job.company_slug for job in kept if (job.source, job.source_job_id) in new)
    return kept, report, passed_new


def run_filter(result: CrawlResult, companies: Sequence[Company]) -> tuple[FilterReport, Counter[str]]:
    _, report, passed_new = filter_run(result, companies)
    return report, passed_new


def format_rank(run: RankRun, ledger: LlmLedger) -> str:
    """Counts only: safe for public logs."""
    r = run.report
    fallback = ", ".join(f"{reason} {n}" for reason, n in sorted(r.fallback.items())) or "none"
    cost = f"${ledger.cost_usd:.4f}" + (f" (+{ledger.unpriced} unpriced calls)" if ledger.unpriced else "")
    return "\n".join(
        [
            "",
            "ranking",
            f"  to rank: {r.candidates:,} jobs without an LLM ranking for this profile "
            f"({r.retried:,} from earlier runs, {r.skipped_stale:,} stale skipped, "
            f"{r.refiltered_out:,} dropped by full-posting years)",
            f"  ranked by LLM: {r.llm:,}; "
            f"waiting for the next run: {sum(r.fallback.values()):,} ({fallback})",
            f"  descriptions: {r.truncated:,} truncated, {r.no_description:,} missing, "
            f"{r.details_fetched:,} fetched, {r.descriptions_saved:,} saved; "
            f"fit corrected: {r.fit_mismatch:,}",
            f"  tokens: {ledger.input_tokens:,} in ({ledger.cached_ratio:.0%} cached) / "
            f"{ledger.output_tokens:,} out; budget {r.budget_used:,} of {r.budget_limit:,}; cost {cost}",
        ]
    )


def format_top(run: RankRun, n: int = TOP_JOBS) -> str:
    """The best-scored jobs with fit and reason: job data, so local terminals only (never CI)."""
    best = sorted(run.ranked, key=lambda r: (-r.score, r.company.slug, r.job.title))[:n]
    if not best:
        return ""
    lines = ["", f"top {len(best)} by score"]
    for r in best:
        model = " [rule]" if r.fallback else ""
        lines.append(f"  {r.score:>3} {r.fit:<6} {r.company.name} | {r.job.title}{model}")
        lines.append(f"             {r.reason}")
        lines.append(f"             {r.job.url}")
    return "\n".join(lines)


def format_filter(
    report: FilterReport, passed_new: Counter[str], startup_slugs: AbstractSet[str] = frozenset()
) -> str:
    """Counts only: safe for public logs. Startup-board companies share one row (up to 150 of them)."""
    rows = [
        (slug, f"{n:,}", f"{report.after[slug]:,}", f"{passed_new[slug]:,}")
        for slug, n in report.before.items()
        if slug not in startup_slugs
    ]
    startups = [slug for slug in report.before if slug in startup_slugs]
    if startups:
        rows.append(
            (
                f"startup boards ({len(startups)})",
                f"{sum(report.before[s] for s in startups):,}",
                f"{sum(report.after[s] for s in startups):,}",
                f"{sum(passed_new[s] for s in startups):,}",
            )
        )
    lines = ["", "rule filter", *_table(FILTER_COLUMNS, rows)]
    lines += [
        "",
        f"filter: {report.total_before:,} -> {report.total_after:,} passed "
        f"({sum(passed_new.values()):,} new, {report.remote_unspecified:,} labelled Remote (unspecified))",
    ]
    if report.reasons:
        lines += ["", f"top rejection reasons (of {sum(report.reasons.values()):,} rejected):"]
        width = max(len(reason) for reason, _ in report.reasons.most_common(TOP_REASONS))
        lines += [f"  {reason.ljust(width)}  {n:,}" for reason, n in report.reasons.most_common(TOP_REASONS)]
    return "\n".join(lines)


@dataclass(frozen=True)
class RunOutput:
    crawl: CrawlResult
    survivors: list[NormalizedJob]
    report: FilterReport
    passed_new: Counter[str]
    rank: RankRun | None = None
    ledger: LlmLedger | None = None
    rank_failed: str | None = None  # nothing could be ranked: why, in plain words for the email
    held: frozenset[int] = frozenset()  # then: the job ids kept for the next run
    rank_note: str | None = None  # why ranking was skipped or failed (safe to print)
    profile: ProfileSync | None = None
    yc_note: str | None = None  # the YC directory step (counts only)
    board_note: str | None = None  # the board-detection step (counts only)
    startup_note: str | None = None  # the startup-board crawl (counts only)
    startup_slugs: frozenset[str] = frozenset()  # companies crawled through startup boards
    yc_jobs_note: str | None = None  # the YC job pages step and the duplicate merge (counts only)
    signal_note: str | None = None  # signals found from stored data (counts only)
    suggest_note: str | None = None  # take-your-shot suggestions (counts only)
    stale_note: str | None = None  # jobs closed after MISSED_RUNS missed runs (count only)


@dataclass(frozen=True)
class YcStep:
    """The YC directory step of a full, sending run: config, or why it is skipped."""

    config: YcDirectoryConfig | None
    registry_slugs: frozenset[str]
    skip: str | None = None


def yc_step(
    config: YcDirectoryConfig | None, companies: list[Company], *, dry_run: bool, partial: bool
) -> YcStep:
    slugs = frozenset(c.slug for c in companies)
    if dry_run:
        return YcStep(config, slugs, skip="yc: skipped (dry run; see python -m jobagent.jobs.yc)")
    if partial:
        return YcStep(config, slugs, skip="yc: skipped (--company run)")
    return YcStep(config, slugs)


async def _yc_step(session: Session, http: PoliteClient, step: YcStep | None) -> str | None:
    """Once a day, before the crawl. A failure is a note, never the run's failure."""
    if step is None:
        return None
    if step.skip:
        return step.skip
    try:
        return await ingest_if_due(
            session, http, config=step.config, registry_slugs=step.registry_slugs, now=now_utc()
        )
    except Exception as exc:  # e.g. the database: the crawl still runs
        session.rollback()
        return f"yc: failed: {type(exc).__name__}"


@dataclass(frozen=True)
class BoardStep:
    """Board detection in a full, sending run: config, or why it is skipped."""

    config: BoardDetectConfig | None
    registry_slugs: frozenset[str]
    skip: str | None = None


def board_step(
    config: BoardDetectConfig | None, companies: list[Company], *, dry_run: bool, partial: bool
) -> BoardStep:
    slugs = frozenset(c.slug for c in companies)
    if dry_run:
        return BoardStep(config, slugs, skip="boards: skipped (dry run; see python -m jobagent.jobs.boards)")
    if partial:
        return BoardStep(config, slugs, skip="boards: skipped (--company run)")
    return BoardStep(config, slugs)


@dataclass(frozen=True)
class StartupStep:
    """The startup-board crawl in a full, sending run, or why it is skipped."""

    registry_slugs: frozenset[str]
    retry_days: int
    skip: str | None = None
    limit: int = startup_boards_.MAX_BOARDS_PER_RUN


def startup_step(
    config: BoardDetectConfig | None, companies: list[Company], *, dry_run: bool, partial: bool
) -> StartupStep:
    slugs = frozenset(c.slug for c in companies)
    retry_days = (config or BoardDetectConfig()).retry_days
    if dry_run:
        skip = "startup boards: skipped (dry run; see python -m jobagent.jobs.startups)"
        return StartupStep(slugs, retry_days, skip=skip)
    if partial:
        return StartupStep(slugs, retry_days, skip="startup boards: skipped (--company run)")
    return StartupStep(slugs, retry_days)


def _startup_crawl(session: Session, step: StartupStep | None) -> tuple[StartupCrawl | None, str | None]:
    """The boards for this run's crawl, or a note (skipped / failed). A failure never stops the run."""
    if step is None:
        return None, None
    if step.skip:
        return None, step.skip
    try:
        found, bad_slugs = board_store.boards(session, step.registry_slugs)
        session.commit()
    except Exception as exc:  # e.g. the database before migration 0012: the crawl still runs
        session.rollback()
        return None, f"startup boards: failed: {type(exc).__name__}"
    report = startup_boards_.StartupReport(total=len(found), bad_slugs=bad_slugs)
    boards = startup_boards_.take(found, step.limit)
    return StartupCrawl(boards, report, now=now_utc(), retry_days=step.retry_days), None


@dataclass(frozen=True)
class YcJobsStep:
    """The YC job pages step in a full run, or why it is skipped."""

    registry_slugs: frozenset[str]
    skip: str | None = None
    limit: int = yc_jobs_.MAX_PAGES_PER_RUN


def yc_jobs_step(companies: list[Company], *, dry_run: bool, partial: bool) -> YcJobsStep:
    slugs = frozenset(c.slug for c in companies)
    if dry_run:
        return YcJobsStep(slugs, skip="yc jobs: skipped (dry run; see python -m jobagent.jobs.yc_jobs)")
    if partial:
        return YcJobsStep(slugs, skip="yc jobs: skipped (--company run)")
    return YcJobsStep(slugs)


@dataclass(frozen=True)
class YcJobsPlan:
    """The YC pages to fetch this run (capped, in rotation order) and what the fetch needs to know."""

    targets: list[yc_store.YcTarget]
    known: dict[int, frozenset[str]]  # company id -> its stored YC job ids
    board_keys: dict[int, frozenset[DedupeKey]]  # company id -> its board jobs' dedupe keys
    report: yc_jobs_.YcReport
    now: datetime


def _yc_jobs_plan(session: Session, step: YcJobsStep | None) -> tuple[YcJobsPlan | None, str | None]:
    """Select and prepare (source rows) before the crawl. A failure is a note, never the run's."""
    if step is None:
        return None, None
    if step.skip:
        return None, step.skip
    try:
        now = now_utc()
        found, bad = yc_store.targets(session, step.registry_slugs)
        chosen = yc_store.ensure_sources(session, yc_jobs_.order(found, now)[: max(step.limit, 0)])
        stored = repo.known_job_ids_by_source(session, [t.source_id for t in chosen if t.source_id])
        known = {t.company_id: stored[t.source_id] for t in chosen if t.source_id}
        keys: dict[int, set[DedupeKey]] = {}
        for company_id, slug, title, country in yc_store.board_jobs(session, [t.company_id for t in chosen]):
            key = stored_key(slug, title, country)
            if key is not None:
                keys.setdefault(company_id, set()).add(key)
        session.commit()
    except Exception as exc:  # e.g. the database before migration 0014: the crawl still runs
        session.rollback()
        return None, f"yc jobs: failed: {type(exc).__name__}"
    report = yc_jobs_.YcReport(total=len(found), bad_slugs=bad)
    board_keys = {k: frozenset(v) for k, v in keys.items()}
    return YcJobsPlan(chosen, known, board_keys, report, now), None


async def _yc_jobs_fetch(
    plan: YcJobsPlan | None, spec: SearchSpec, http: PoliteClient
) -> yc_jobs_.YcFetch | None:
    if plan is None:
        return None
    return await yc_jobs_.fetch(plan.targets, spec, http, known=plan.known, board_keys=plan.board_keys)


def _yc_jobs_store(
    session: Session,
    result: CrawlResult,
    plan: YcJobsPlan | None,
    fetched: yc_jobs_.YcFetch | None,
    note: str | None,
) -> tuple[CrawlResult, list[Company], str | None]:
    """Store the YC pages (after every board), then merge YC duplicates of board jobs (every run).
    Returns the crawl result with YC jobs added and merged ones taken out, the YC companies (for the
    filter and ranking) and the step's note. A failure is a note, never the run's failure."""
    companies: list[Company] = []
    new = set(result.new_job_ids)
    jobs = list(result.jobs)
    try:
        if plan is not None and fetched is not None:
            stored = yc_jobs_.store_all(session, result.run_id, fetched, plan.now, plan.report)
            new |= stored.new_job_ids
            jobs += stored.jobs
            companies = [t.company for t in plan.targets]
            note = plan.report.summary()
        merge = merge_yc_duplicates(session, result.run_id)
        session.commit()
    except Exception as exc:  # the crawl's own jobs are stored and committed already
        session.rollback()
        return result, companies, f"yc jobs: failed: {type(exc).__name__}"
    if plan is not None:
        plan.report.merged = merge.merged
        note = plan.report.summary()
    jobs = [c for c in jobs if (c.job.source, c.job.source_job_id) not in merge.merged_keys]
    jobs = [
        replace(c, is_new=False) if (c.job.source, c.job.source_job_id) in merge.not_new_keys else c
        for c in jobs
    ]
    return replace(result, new_job_ids=frozenset(new - merge.not_new), jobs=jobs), companies, note


def startup_companies(startups: StartupCrawl | None) -> list[Company]:
    """One Company per startup crawled (a company with two boards appears once)."""
    return list({b.company.slug: b.company for b in (startups.boards if startups else ())}.values())


async def _board_step(session: Session, http: PoliteClient, step: BoardStep | None) -> str | None:
    """Up to the day's cap, after the YC step and before the crawl. A failure is a note only."""
    if step is None:
        return None
    if step.skip:
        return step.skip
    if step.config is None:
        return "boards: off (no board_detect in companies.yaml)"
    try:
        report = await run_detection(
            session, http, config=step.config, registry_slugs=step.registry_slugs, now=now_utc(), apply=True
        )
    except Exception as exc:  # e.g. the database: the crawl still runs
        session.rollback()
        return f"boards: failed: {type(exc).__name__}"
    return report.summary(applied=True)


async def _run(
    session: Session,
    companies: list[Company],
    specs: dict[Tier, SearchSpec],
    settings: Settings,
    yc: YcStep | None = None,
    boards: BoardStep | None = None,
    startup: StartupStep | None = None,
    yc_jobs: YcJobsStep | None = None,
    timer: StepTimer | None = None,
    partial: bool = False,
) -> RunOutput:
    timer = timer or StepTimer()
    async with PoliteClient() as http:  # open for the whole run: ranking may call get_details
        with timer.step("yc directory"):
            yc_note = await _yc_step(session, http, yc)
        with timer.step("board detection"):
            board_note = await _board_step(session, http, boards)
        with timer.step("crawl prepare"):
            startups, startup_note = _startup_crawl(session, startup)
            yc_plan, yc_jobs_note = _yc_jobs_plan(session, yc_jobs)
        startup_spec = specs.get(Tier.T1_STARTUP) or SearchSpec(keywords=[], countries=[])
        yc_pages = asyncio.create_task(_yc_jobs_fetch(yc_plan, startup_spec, http))
        try:  # another host: the YC pages load while boards do
            result = await crawl(session, companies, specs, http=http, startups=startups, timer=timer)
            with timer.step("yc pages wait"):
                yc_fetched = await yc_pages
        finally:
            yc_pages.cancel()  # does nothing once it is done
        with timer.step("yc pages store"):
            stale = [stale_step(session)]  # before the merge: a closed board job cannot hide its YC listing
            result, yc_companies, yc_jobs_note = _yc_jobs_store(
                session, result, yc_plan, yc_fetched, yc_jobs_note
            )
        stale.append(stale_step(session))  # the YC pages just stored
        filtering = timer.now()
        signal_note = signals_step(session)
        extra = startup_companies(startups)
        extra += [c for c in yc_companies if c.slug not in {k.slug for k in extra}]
        companies = companies + [c for c in extra if c.slug not in {k.slug for k in companies}]
        survivors, report, passed_new = filter_run(result, companies)
        timer.add("signals and filter", timer.now() - filtering)
        output = RunOutput(
            result,
            survivors,
            report,
            passed_new,
            yc_note=yc_note,
            board_note=board_note,
            startup_note=result.startup.summary() if result.startup else startup_note,
            startup_slugs=frozenset(c.slug for c in extra),
            yc_jobs_note=yc_jobs_note,
            signal_note=signal_note,
            stale_note=stale_summary(stale),
        )
        missing = [name.upper() for name in RANK_SETTINGS if getattr(settings, name) is None]
        if missing:
            return _with(output, rank_note=f"ranking skipped: missing {', '.join(missing)}")
        ledger = LlmLedger()
        client = AsyncOpenAI(api_key=settings.require("openai_api_key"))
        try:
            with timer.step("profile"):
                await ensure_encoding_file(http)
                overrides = settings.profile_overrides_sas_url
                profile = await ensure_profile(
                    session,
                    http=http,
                    client=client,
                    cv_url=settings.require("cv_blob_sas_url"),
                    model=settings.require("profile_model"),
                    overrides_url=overrides.get_secret_value() if overrides else None,
                    ledger=ledger,
                )
                session.commit()
            with timer.step("ranking"):
                tokenizer = load_tokenizer()
                ranked = await rank_survivors(
                    session,
                    survivors,
                    {c.slug: c for c in companies},
                    sources=result.sources,
                    client=client,
                    profile=profile,
                    model=settings.require("rank_model"),
                    tokenizer=tokenizer,
                    token_budget=settings.rank_token_budget or DEFAULT_TOKEN_BUDGET,
                    ledger=ledger,
                    run_id=result.run_id,
                    options=RANK_OPTIONS,
                    retry_waiting=not partial,
                )
                session.commit()
            with timer.step("suggestions"):
                suggest_note = await suggest_step(
                    session,
                    client=client,
                    profile=profile,
                    settings=settings,
                    tokenizer=tokenizer,
                    run_id=result.run_id,
                    rank_ledger=ledger,
                )
        except RANK_ERRORS as exc:
            session.rollback()
            held, note = hold_step(session, survivors)
            return _with(
                output,
                ledger=ledger,
                rank_note=f"ranking failed: {exc}{note}",
                rank_failed=rank_failed_text(exc),
                held=held,
            )
        finally:
            await client.close()
        return _with(output, rank=ranked, ledger=ledger, profile=profile, suggest_note=suggest_note)


def rank_failed_text(exc: Exception) -> str:
    """Why nothing could be ranked, in fixed plain words (never the message)."""
    if isinstance(exc, LlmError):
        return rank_warning.PLAIN[exc.reason]
    if isinstance(exc, OverridesError):
        return "the profile overrides file could not be read"
    if isinstance(exc, CvError | ProfileError):
        return "the CV could not be read"
    return "a file it needs could not be downloaded"


def hold_step(session: Session, survivors: Sequence[NormalizedJob]) -> tuple[frozenset[int], str]:
    """Keep this run's new jobs for the next run (rank.hold_unranked), committed on its own: their ids, and
    a note (counts and error type only)."""
    try:
        held = hold_unranked(session, survivors)
        session.commit()
    except Exception as exc:
        session.rollback()
        return frozenset(), f"; its jobs could not be kept ({type(exc).__name__})"
    return frozenset(held), f"; {len(held):,} jobs kept for the next run"


def rank_failures(output: RunOutput) -> RankFailures:
    if output.rank_failed:
        return RankFailures(dict.fromkeys(output.held, "step"), output.rank_failed)
    jobs = {r.job_id: r.fallback for r in output.rank.ranked if r.fallback} if output.rank else {}
    return RankFailures(jobs)


async def suggest_step(
    session: Session,
    *,
    client: AsyncOpenAI,
    profile: ProfileSync,
    settings: Settings,
    tokenizer: Tokenizer,
    run_id: int,
    rank_ledger: LlmLedger,
) -> str:
    """Take-your-shot suggestions (pipeline/suggest), committed on their own; their LLM cost is added
    to the run's. Any failure is reported as "suggest: failed (<ErrorType>)" and never stops the
    digest; the type only, never the message (it can quote values). Off (no rows, no calls) unless
    SUGGEST_ENABLED is true."""
    if not settings.suggest_enabled:
        return SUGGEST_OFF
    ledger = LlmLedger()
    try:
        run = await suggest_today(
            session,
            client=client,
            profile=profile,
            model=settings.require("rank_model"),
            tokenizer=tokenizer,
            token_budget=settings.suggest_token_budget or SUGGEST_TOKEN_BUDGET,
            ledger=ledger,
            now=now_utc(),
            options=RANK_OPTIONS,
        )
        if ledger.calls:
            repo.set_run_cost(session, run_id, rank_ledger.cost_usd + ledger.cost_usd)
        session.commit()
    except Exception as exc:  # a suggester bug must not cost the digest
        session.rollback()
        return f"suggest: failed ({type(exc).__name__})"
    return run.report.summary()


COMMANDS_OFF = "commands: off (COMMANDS_ENABLED=false)"
InboxFactory = Callable[[Settings], AlertInbox]


def _inbox(settings: Settings) -> AlertInbox:
    return GmailAlertInbox(gmail_service(settings))


def commands_step(session: Session, settings: Settings, inbox_factory: InboxFactory = _inbox) -> str:
    """Read and apply my replies, then record how the reading went (db/commands.reading_warning). Counts
    only. Any failure is a summary line and never stops the run; the type only, never the message."""
    if not settings.commands_on:
        return COMMANDS_OFF
    missing = missing_gmail_settings(settings)
    if missing:
        return f"commands: not read, missing {', '.join(missing)}"
    counts: dict[str, int] = {}
    try:
        report = read_replies(session, inbox_factory(settings), settings.require("digest_to"), now_utc())
        error, line, counts = report.failure, report.summary(), report.counts()
    except Exception as exc:  # e.g. the database
        session.rollback()
        error = type(exc).__name__
        line = f"commands: failed ({error})"
    try:
        command_store.record_reading(session, ok=error is None, counts=counts, error=error)
        session.commit()
    except Exception as exc:
        session.rollback()
        line += f"; not recorded ({type(exc).__name__})"
    return line


MISSED_RUNS = 3  # full crawls in a row without a job before it counts as closed


def stale_step(session: Session) -> int | str:
    """Close the jobs their board no longer lists (repo.mark_stale), committed on its own: the count, or the
    error type. A failure never stops the run. Failed and empty crawls are not missed runs (upsert_jobs)."""
    try:
        closed = repo.mark_stale(session, MISSED_RUNS)
        session.commit()
    except Exception as exc:
        session.rollback()
        return type(exc).__name__
    return closed


def stale_summary(results: Sequence[int | str]) -> str:
    closed = sum(r for r in results if isinstance(r, int))
    failed = [r for r in results if isinstance(r, str)]
    note = f"; failed ({', '.join(failed)})" if failed else ""
    return f"closed jobs: {closed:,} missing from {MISSED_RUNS} full crawls in a row{note}"


def size_step(session: Session, settings: Settings) -> str:
    """The database's size, for the run summary; a failure never stops the run."""
    try:
        limit = settings.storage_limit_mb or backups.DEFAULT_LIMIT_MB
        return backups.size_line(backups.size_bytes(session), limit)
    except Exception as exc:
        session.rollback()
        return f"database: size not read ({type(exc).__name__})"


def health_step(session: Session, result: CrawlResult) -> str:
    """Remember which companies.yaml boards did not work this run (db/board_health). Full sending runs only.
    Counts only; a failure never stops the run."""
    crawled = {
        (o.company_slug, o.source): board_health.Crawled(o.fetched, o.errors)
        for o in result.outcomes
        if not o.blocked
    }
    try:
        bad = board_health.record(session, crawled, now_utc())
        session.commit()
    except Exception as exc:
        session.rollback()
        return f"board check: failed ({type(exc).__name__})"
    return f"board check: {bad} of {len(crawled)} boards not working"


def signals_step(session: Session) -> str:
    """Signals from what this run stored (pipeline/signals), committed on their own. Any failure is
    reported in the run summary as "signals: failed (<ErrorType>)" and never stops ranking or the
    digest; the type only, never the message (it can quote values)."""
    try:
        report = detect_signals(session, now_utc())
        session.commit()
    except Exception as exc:  # a signals bug must not cost the digest
        session.rollback()
        return f"signals: failed ({type(exc).__name__})"
    return report.summary()


def _with(output: RunOutput, **changes: Any) -> RunOutput:
    return replace(output, **changes)


QUIET_LOGGERS = ("httpx", "openai")


def configure_logging() -> None:
    """INFO for our own counts-only lines. httpx: one INFO line per request floods public logs.
    openai: its DEBUG lines carry whole requests (profile, job text); pinned to WARNING even when
    OPENAI_LOG=debug is set, since the SDK reads that at import time."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()
    if args.check_settings:
        _report_settings(settings)
        return 0

    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    try:
        companies = load_registry(args.path)
        specs = load_search_specs(args.path)
        yc_config = load_yc_directory(args.path)
        board_config = load_board_detect(args.path)
    except RegistryError as exc:
        print(f"Registry error: {exc}", file=sys.stderr)
        return 1
    all_companies = companies  # the YC step protects every registry slug, even on a --company run
    if args.company:
        unknown = sorted(set(args.company) - {c.slug for c in companies})
        if unknown:
            print(f"Unknown company: {', '.join(unknown)}", file=sys.stderr)
            return 1
        companies = [c for c in companies if c.slug in args.company]

    configure_logging()
    clock = run_times.RunClock(StepTimer())
    engine = make_engine(settings.require("database_url"))
    digest_lines: list[str] = []
    digest_code = 0
    time_lines: list[str] = []
    try:
        with Session(engine) as session:
            partial = bool(args.company)
            if not args.dry_run and not partial:
                start_clock(session, clock)
            command_note = None
            if not args.dry_run and not partial:
                with clock.timer.step("reply commands"):
                    command_note = commands_step(session, settings)
            yc = yc_step(yc_config, all_companies, dry_run=args.dry_run, partial=partial)
            boards = board_step(board_config, all_companies, dry_run=args.dry_run, partial=partial)
            startup = startup_step(board_config, all_companies, dry_run=args.dry_run, partial=partial)
            yc_jobs = yc_jobs_step(all_companies, dry_run=args.dry_run, partial=partial)
            output = asyncio.run(
                _run(session, companies, specs, settings, yc, boards, startup, yc_jobs, clock.timer, partial)
            )
            health_note = None
            if not args.dry_run and not partial:
                health_note = health_step(session, output.crawl)
            if output.profile is not None or output.rank_failed:
                with clock.timer.step("digest"):
                    digest_lines, digest_code = digest_step(
                        session,
                        output.profile,
                        run_id=output.crawl.run_id,
                        settings=settings,
                        dry_run=args.dry_run,
                        clock=clock,
                        failures=rank_failures(output),
                    )
            time_lines = finish_clock(session, clock)
            size_note = size_step(session, settings)
    finally:
        engine.dispose()
    for note in (command_note, output.yc_note, output.board_note, output.startup_note, output.yc_jobs_note):
        if note:
            print(note)
    print(format_summary(output.crawl, output.signal_note))
    for note in (output.stale_note, health_note):
        if note:
            print(note)
    print(format_filter(output.report, output.passed_new, output.startup_slugs))
    if output.rank is not None and output.ledger is not None:
        print(format_rank(output.rank, output.ledger))
        if not in_ci():
            print(format_top(output.rank))
    if output.suggest_note:
        print(output.suggest_note)
    if digest_lines:
        print("\n" + "\n".join(digest_lines))
    print("\n" + "\n".join(time_lines))
    print(size_note)
    code = digest_code
    if output.rank_note:
        print(f"\n{output.rank_note}", file=sys.stderr)
        code = max(code, 1 if output.rank_note.startswith("ranking failed") else 0)
    final_ping(code, dry_run=args.dry_run, settings=settings)  # the very last step
    return code


TIMES_FAILED = "run times: could not be recorded"


def start_clock(session: Session, clock: run_times.RunClock) -> None:
    """This run's row in the run-time history; a failure is a note in the summary, never the run's."""
    try:
        row_id = run_times.start(session)
        session.commit()
    except Exception as exc:
        session.rollback()
        log.warning("%s (%s)", TIMES_FAILED, type(exc).__name__)
        clock.failed = True
        return
    clock.row_id = row_id


def finish_clock(session: Session, clock: run_times.RunClock) -> list[str]:
    """Close the row; the summary's time line, and a note when the row could not be written."""
    lines = [clock.timer.summary()] + ([TIMES_FAILED] if clock.failed else [])
    try:
        run_times.finish(session, clock)
        session.commit()
    except Exception as exc:
        session.rollback()
        lines.append(f"{TIMES_FAILED} ({type(exc).__name__})")
    return lines


def final_ping(code: int, *, dry_run: bool, settings: Settings) -> bool | None:
    """Dead-man's switch: ping HEALTHCHECK_URL after a successful SENDING run only (a dry run must
    not hide stopped sends). Returns the ping result, or None when no ping was due. Never raises,
    and never changes the run's exit code."""
    if code != 0 or dry_run or settings.healthcheck_url is None:
        return None
    return healthcheck.ping(settings.require("healthcheck_url"))


def format_digest_counts(digest: Digest) -> str:
    """Counts only: safe for public logs."""
    parts = ", ".join(f"{s.name}: {len(s.full)} full + {len(s.compact)} compact" for s in digest.sections)
    companies = f"{len(digest.hot)} hot signals, {len(digest.shots)} take your shot" if digest.items else ""
    body = "; ".join(p for p in (parts, companies) if p)
    waiting = f", {digest.waiting} waiting" if digest.waiting else ""
    return f"digest: {digest.count} lines ({len(digest.job_ids)} jobs){waiting}; {body}"


def write_and_count(digest: Digest) -> tuple[str, Path]:
    """Write out/digest.html; the counts line with the email's size (Gmail cuts off about 102 KB)."""
    path = write_digest(digest)
    return f"{format_digest_counts(digest)}; {path.stat().st_size / 1024:.0f} KB", path


NO_FAILURES = RankFailures()
REPLIES_FAILED = "The results of your reply commands could not be shown in this run."
STARTUPS_FAILED = "Hot signals and Take your shot could not be built in this run."


def next_digest(
    session: Session,
    profile: ProfileSync | None,
    settings: Settings,
    now: datetime,
    clock: run_times.RunClock | None = None,
    failures: RankFailures = NO_FAILURES,
) -> tuple[Digest | None, list[str]]:
    """The digest to send now, and counts-only lines about its startups. A bug in the startup sections
    must not cost the jobs: it is a line in the run summary and a warning in the email (a footer bug: the
    line only). No profile (its step failed): no jobs and no startups, only the warnings and replies."""
    lines: list[str] = []
    warnings: tuple[str, ...] = ()
    startups, footer, replies = StartupLines(), None, ReplyBlock()
    try:
        slow = run_times.warning(session, clock or run_times.RunClock(StepTimer()), now)
        warnings += (slow,) if slow else ()
    except Exception as exc:
        session.rollback()
        lines.append(f"run times: warning failed ({type(exc).__name__})")
    try:
        replies = reply_block(session)
        unread = command_store.reading_warning(session) if settings.commands_on else None
        warnings += (unread,) if unread else ()
    except Exception as exc:  # also a preview before migration 0017; the results wait for the next digest
        session.rollback()
        replies = ReplyBlock()
        lines.append(f"commands block: failed ({type(exc).__name__})")
        warnings += (REPLIES_FAILED,)
    board_ids: tuple[int, ...] = ()
    try:
        broken = board_health.warning(session)
        if broken is not None:
            warnings, board_ids = (*warnings, broken.text), broken.source_ids
    except Exception as exc:
        session.rollback()
        lines.append(f"board check: warning failed ({type(exc).__name__})")
    notices: tuple[str, ...] = ()
    try:
        found = backups.notices(session, now, settings.storage_limit_mb or backups.DEFAULT_LIMIT_MB)
        warnings += tuple(notice.text for notice in found)
        notices = tuple(notice.key for notice in found)
    except Exception as exc:
        session.rollback()
        lines.append(f"backup and storage warnings: failed ({type(exc).__name__})")
    rank_alert = None
    try:
        rank_alert = rank_warning.warning(session, failures, now.date())
    except Exception as exc:
        session.rollback()
        lines.append(f"ranking warning: failed ({type(exc).__name__})")
    if profile is None:
        digest = build_digest(
            (),
            now.date(),
            (*yc_store.warnings(session), *warnings),
            commands=settings.commands_on,
            replies=replies,
            board_ids=board_ids,
            rank_alert=rank_alert,
            notices=notices,
        )
        return digest, lines
    jobs = select_digest(session, profile.effective_hash, now.date())  # the job sections alone
    try:
        startups = startup_lines(
            session,
            now=now,
            effective_hash=profile.effective_hash,
            suggest_enabled=bool(settings.suggest_enabled),
            in_email=jobs.job_ids | jobs.waiting_ids if jobs else frozenset(),
        )
    except Exception as exc:  # the type only: a message can quote values
        session.rollback()
        lines.append(f"startup sections: failed ({type(exc).__name__})")
        warnings += (STARTUPS_FAILED,)
    try:
        footer = footer_text(profile.profile, profile.cv_updated, now.date())
    except Exception as exc:
        lines.append(f"digest footer: failed ({type(exc).__name__})")
    summary = startups.summary()
    if summary:
        lines.append(summary)
    digest = select_digest(
        session,
        profile.effective_hash,
        now.date(),
        warnings=warnings,
        hot=startups.hot,
        shots=startups.shots,
        footer=footer,
        commands=settings.commands_on,
        replies=replies,
        board_ids=board_ids,
        rank_alert=rank_alert,
        notices=notices,
    )
    return digest, lines


MailerFactory = Callable[[Settings], Mailer]


def digest_step(
    session: Session,
    profile: ProfileSync | None,
    *,
    run_id: int,
    settings: Settings,
    dry_run: bool,
    clock: run_times.RunClock | None = None,
    failures: RankFailures = NO_FAILURES,
    mailer_factory: MailerFactory = GmailMailer.from_settings,
) -> tuple[list[str], int]:
    """Build the digest, write out/digest.html, and (unless dry_run) send it exactly once.
    Returns lines to print (counts only) and an exit code (1 when a send failed or cannot run)."""
    now = now_utc()
    if dry_run:
        digest, notes = next_digest(session, profile, settings, now, clock, failures)
        if digest is None:
            return [*notes, "digest: no new jobs, no digest"], 0
        counts, path = write_and_count(digest)
        return [*notes, f"{counts} -> {path} (dry run, not sent)"], 0

    missing = missing_gmail_settings(settings)
    if missing:
        digest, notes = next_digest(session, profile, settings, now, clock, failures)
        written = " ({} -> {})".format(*write_and_count(digest)) if digest else ""
        return [f"digest not sent: missing {', '.join(missing)}{written}", *notes], 1

    mailer = mailer_factory(settings)
    lines: list[str] = []
    code = 0
    settled = reconcile(session, mailer)
    if settled.by_message_id or settled.by_subject or settled.failed:
        lines.append(
            f"digest reconcile: runs {settled.by_message_id} found by Message-ID, "
            f"{settled.by_subject} by subject token, {settled.failed} not sent (their jobs go out now)"
        )
    if settled.errors:
        lines += [f"digest reconcile failed, jobs held back: {e}" for e in settled.errors]
        code = 1
    digest, notes = next_digest(session, profile, settings, now, clock, failures)
    lines += notes
    if digest is None:
        return [*lines, "digest: no new jobs, no email"], code
    counts, _ = write_and_count(digest)
    delivery = deliver(session, digest, run_id=run_id, to=settings.require("digest_to"), mailer=mailer)
    if delivery.status == "sent":
        return [*lines, f"{counts} -> sent (run {run_id})"], code
    return [*lines, f"digest send failed (run {run_id}): {delivery.error}; next run retries"], 1


if __name__ == "__main__":
    sys.exit(main())
