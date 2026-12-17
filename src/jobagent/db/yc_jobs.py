"""YC job pages in the database (Brick 27): which hiring startups to fetch, and their fetch state.

Each fetched company has a `source` row (kind and platform "yc", tenant = the YC slug): last_crawled_at
orders the rotation, failed_runs counts 404s in a row, status "stale" stops fetching until the YC
directory says the company's hiring changed (repo.upsert_yc_company calls reactivate). One ingest_run
row per run (name "yc_jobs") records whether the YC host was reachable, for the digest warning.

Functions take a Session and never commit.
"""

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased

from jobagent.core import models as core
from jobagent.db import ingest_runs, repo
from jobagent.db.models import Company, IngestRun, Job, Run, Source
from jobagent.db.repo import ACTIVE, CONFIRMED, REGISTRY, STALE

PLATFORM = core.Platform.YC.value
KIND = "yc"
GONE_AFTER = 3  # 404s in a row before a company's YC page stops being fetched
INGEST_NAME = "yc_jobs"
DIRECTORY_NAME = "yc"  # ingest/yc_directory.NAME: the daily YC directory ingestion
BLOCKED_WARN_AFTER = 3  # runs in a row with the YC host blocked before the digest warns
BOARD_PLATFORMS = tuple(p.value for p in (core.Platform.GREENHOUSE, core.Platform.LEVER, core.Platform.ASHBY))


@dataclass(frozen=True)
class YcTarget:
    """One hiring startup whose YC jobs page may be fetched."""

    company: core.Company
    company_id: int
    has_board: bool  # an active Greenhouse / Lever / Ashby board of its own
    source_id: int | None  # its "yc" source; None until first fetched (and in dry runs)
    last_fetched_at: datetime | None


def targets(session: Session, registry_slugs: AbstractSet[str]) -> tuple[list[YcTarget], int]:
    """Confirmed Tier 1 Startups with is_hiring = true outside companies.yaml whose YC page is not
    stopped (a stale "yc" source), unordered; and the number skipped for a slug the core model
    rejects. Reads no column added by migration 0014 (dry runs work before it)."""
    board = aliased(Source)  # apart from the outer join's Source (the company's "yc" row)
    has_board = exists().where(
        board.company_id == Company.id, board.platform.in_(BOARD_PLATFORMS), board.status == ACTIVE
    )
    stmt = (
        select(
            Company.id,
            Company.slug,
            Company.name,
            Company.india_presence,
            Company.europe_presence,
            Company.us_transfer_path,
            has_board.label("has_board"),
            Source.id.label("source_id"),
            Source.status.label("source_status"),
            Source.last_crawled_at,
        )
        .outerjoin(Source, and_(Source.company_id == Company.id, Source.platform == PLATFORM))
        .where(
            Company.tier == core.Tier.T1_STARTUP.value,
            Company.review_status == CONFIRMED,
            Company.is_hiring.is_(True),
            or_(Company.source_list.is_(None), Company.source_list != REGISTRY),
            or_(Source.id.is_(None), Source.status == ACTIVE),
        )
    )
    out: list[YcTarget] = []
    bad = 0
    for r in session.execute(stmt).all():
        if r.slug in registry_slugs:
            continue
        try:
            company = core.Company(
                slug=r.slug,
                name=r.name,
                tier=core.Tier.T1_STARTUP,
                india_presence=r.india_presence,
                europe_presence=r.europe_presence,
                us_transfer_path=r.us_transfer_path,
                sources=[core.SourceConfig(platform=core.Platform.YC, tenant=r.slug)],
            )
        except ValidationError:
            bad += 1
            continue
        out.append(YcTarget(company, r.id, bool(r.has_board), r.source_id, r.last_crawled_at))
    return out, bad


def ensure_sources(session: Session, chosen: list[YcTarget]) -> list[YcTarget]:
    """The same targets, each with its "yc" source row (created on first fetch)."""
    missing = [t for t in chosen if t.source_id is None]
    if missing:
        session.execute(
            pg_insert(Source)
            .values(
                [
                    {"company_id": t.company_id, "kind": KIND, "platform": PLATFORM, "tenant": t.company.slug}
                    for t in missing
                ]
            )
            .on_conflict_do_nothing(constraint="uq_source_company_id_platform_tenant")
        )
    rows = session.execute(
        select(Source.company_id, Source.id).where(
            Source.platform == PLATFORM, Source.company_id.in_([t.company_id for t in chosen])
        )
    )
    ids = {r.company_id: r.id for r in rows}
    return [
        YcTarget(t.company, t.company_id, t.has_board, ids[t.company_id], t.last_fetched_at) for t in chosen
    ]


def record_ok(session: Session, source_id: int, now: datetime) -> None:
    """A page read (no jobs included): the 404 count resets."""
    session.execute(update(Source).where(Source.id == source_id).values(last_crawled_at=now, failed_runs=0))


def record_transient(session: Session, source_id: int, now: datetime) -> None:
    """A timeout, 5xx or unexpected page: tried, count unchanged (so the rotation moves on)."""
    session.execute(update(Source).where(Source.id == source_id).values(last_crawled_at=now))


def record_gone(session: Session, source_id: int, now: datetime) -> bool:
    """A 404. True when this made it GONE_AFTER in a row: the page stops being fetched (the source goes
    stale and its active jobs close) until the company's is_hiring changes."""
    failed = session.execute(
        update(Source)
        .where(Source.id == source_id)
        .values(failed_runs=Source.failed_runs + 1, last_crawled_at=now)
        .returning(Source.failed_runs)
    ).scalar_one()
    if failed < GONE_AFTER:
        return False
    session.execute(update(Source).where(Source.id == source_id).values(status=STALE))
    session.execute(update(Job).where(Job.source_id == source_id, Job.status == ACTIVE).values(status=STALE))
    return True


def reactivate(session: Session, company_id: int) -> int:
    """The company's hiring changed: its stopped YC page is fetched again (see repo.reactivate_yc_page)."""
    return repo.reactivate_yc_page(session, company_id)


def record_host(session: Session, status: str, counts: dict[str, int], error: str | None = None) -> None:
    """This run's YC step: ingest_runs OK (the host answered), BLOCKED (403, challenge, login wall or
    robots.txt) or FAILED (robots.txt unreachable)."""
    run_id = ingest_runs.start(session, INGEST_NAME)
    ingest_runs.finish(session, run_id, status, counts, error)


def blocked_runs_in_a_row(session: Session) -> int:
    """How many of the latest YC steps in a row found the host blocked."""
    statuses = session.scalars(
        select(IngestRun.status)
        .where(IngestRun.name == INGEST_NAME, IngestRun.status != ingest_runs.RUNNING)
        .order_by(IngestRun.started_at.desc(), IngestRun.id.desc())
        .limit(50)
    )
    count = 0
    for status in statuses:
        if status != ingest_runs.BLOCKED:
            break
        count += 1
    return count


def host_warning(session: Session) -> str | None:
    """The digest's warning once the YC host has been blocked BLOCKED_WARN_AFTER runs in a row."""
    runs = blocked_runs_in_a_row(session)
    if runs < BLOCKED_WARN_AFTER:
        return None
    return (
        f"YC job pages: ycombinator.com has blocked the last {runs} runs (403, challenge, login wall or "
        "robots.txt). YC listings are not being read; check the site."
    )


def directory_runs_blocked(session: Session) -> int:
    """Runs started since the YC directory ingestion was blocked (0 when it is not blocked). A blocked
    ingestion writes no more rows (every later run skips it until --unblock), so the runs are counted
    from the run table: the run that hit the block is the first."""
    latest = session.execute(
        select(IngestRun.status, IngestRun.started_at)
        .where(IngestRun.name == DIRECTORY_NAME, IngestRun.status != ingest_runs.RUNNING)
        .order_by(IngestRun.started_at.desc(), IngestRun.id.desc())
        .limit(1)
    ).first()
    if latest is None or latest.status != ingest_runs.BLOCKED:
        return 0
    return (
        session.scalar(select(func.count()).select_from(Run).where(Run.started_at >= latest.started_at)) or 0
    )


def directory_warning(session: Session) -> str | None:
    """The digest's warning once the YC directory has been blocked BLOCKED_WARN_AFTER runs in a row."""
    runs = directory_runs_blocked(session)
    if runs < BLOCKED_WARN_AFTER:
        return None
    return (
        f"YC directory: blocked for the last {runs} runs (403, challenge page or robots.txt); no new YC "
        "companies are added. Check the site, then run python -m jobagent.jobs.yc --unblock."
    )


def warnings(session: Session) -> tuple[str, ...]:
    """Every YC warning due for the digest: the directory, then the job pages."""
    return tuple(w for w in (directory_warning(session), host_warning(session)) if w)


def board_jobs(session: Session, company_ids: list[int]) -> list[tuple[int, str, str, str | None]]:
    """(company id, slug, title, country) of the active jobs on these companies' own boards: a YC job
    matching one is a duplicate (no job page is fetched for it)."""
    if not company_ids:
        return []
    rows = session.execute(
        select(Job.company_id, Company.slug, Job.title, Job.country)
        .join(Source, Source.id == Job.source_id)
        .join(Company, Company.id == Job.company_id)
        .where(Job.company_id.in_(company_ids), Job.status == ACTIVE, Source.platform.in_(BOARD_PLATFORMS))
    )
    return [(r.company_id, r.slug, r.title, r.country) for r in rows]
