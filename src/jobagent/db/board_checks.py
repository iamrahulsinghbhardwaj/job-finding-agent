"""Board detection state (board_check) and the startups still to check (pipeline/board_detect).

Functions take a Session and never commit. error is type and host only.
"""

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.core.models import Platform, Tier
from jobagent.db.models import BoardCheck, Company, Source
from jobagent.db.repo import CONFIRMED, REGISTRY

YC_PLATFORM = "yc"  # core.Platform.YC: the YC jobs page source, never a board

FOUND = "found"
NOT_FOUND = "not_found"
MISMATCH = "mismatch"
BLOCKED = "blocked"
FAILED = "failed"
NOT_STARTED = "not_started"  # an upcoming YC batch: not checked (no requests) until the batch starts
STALE = "stale"  # a found board that failed 3 crawls in a row (pipeline/startup_boards): look again later
OUTCOMES = (FOUND, NOT_FOUND, MISMATCH, BLOCKED, FAILED, NOT_STARTED, STALE)
SOURCE_STALE = "stale"  # source.status of such a board: not crawled, and no longer "has a source"
FAILED_RETRY = timedelta(days=1)  # a timeout or 5xx: try again tomorrow
MAX_ERROR = 300


@dataclass(frozen=True)
class Candidate:
    """A startup to check: confirmed T1_STARTUP with a website and no source yet."""

    company_id: int
    slug: str
    name: str
    website: str
    yc_batch: str | None
    regions: tuple[str, ...]
    is_hiring: bool | None = None  # ordering hint only (see models.Company.is_hiring)


def candidates(
    session: Session, now: datetime, registry_slugs: AbstractSet[str], *, with_state: bool = True
) -> list[Candidate]:
    """Startups without a source whose last check (if any) is due again. companies.yaml companies
    are left alone: their sources are mine. Unordered (see board_detect.order_candidates).

    with_state=False (dry runs) reads neither board_check nor company.regions / is_hiring, so it
    works before migration 0011: no retry state (every startup without a source), no regions, no
    hiring flag."""
    # A stale board does not count: the company goes back to detection once its retry_after is due.
    # Nor does its YC jobs page (platform "yc", Brick 27): that is not a board of its own.
    has_source = exists().where(
        Source.company_id == Company.id, Source.status != SOURCE_STALE, Source.platform != YC_PLATFORM
    )
    columns = [Company.id, Company.slug, Company.name, Company.website, Company.yc_batch]
    filters = [
        Company.tier == Tier.T1_STARTUP.value,
        Company.review_status == CONFIRMED,
        Company.website.is_not(None),
        or_(Company.source_list.is_(None), Company.source_list != REGISTRY),
        ~has_source,
    ]
    if with_state:
        due = or_(
            BoardCheck.id.is_(None),
            and_(BoardCheck.retry_after.is_not(None), BoardCheck.retry_after <= now),
        )
        stmt = (
            select(*columns, Company.regions, Company.is_hiring)
            .outerjoin(BoardCheck, BoardCheck.company_id == Company.id)
            .where(*filters, due)
        )
    else:
        stmt = select(*columns).where(*filters)
    rows = session.execute(stmt).all()
    return [
        Candidate(r.id, r.slug, r.name, r.website, r.yc_batch, tuple(r.regions or ()), r.is_hiring)
        if with_state
        else Candidate(r.id, r.slug, r.name, r.website, r.yc_batch, ())
        for r in rows
        if r.slug not in registry_slugs and r.website
    ]


def checked_today(session: Session, now: datetime) -> int:
    """Companies checked since 00:00 UTC (the daily cap counts these; not_started made no requests)."""
    start = datetime.combine(aware(now).date(), time(), tzinfo=aware(now).tzinfo)
    stmt = (
        select(func.count())
        .select_from(BoardCheck)
        .where(BoardCheck.checked_at >= start, BoardCheck.outcome != NOT_STARTED)
    )
    return session.execute(stmt).scalar_one()


def retry_after(outcome: str, now: datetime, retry_days: int) -> datetime | None:
    """When to look again: never automatically for found and blocked (a block is for me to check)."""
    if outcome in (NOT_FOUND, MISMATCH, STALE):
        return now + timedelta(days=retry_days)
    if outcome == FAILED:
        return now + FAILED_RETRY
    return None


def record(
    session: Session,
    company_id: int,
    outcome: str,
    *,
    now: datetime,
    retry_days: int,
    platform: Platform | None = None,
    tenant: str | None = None,
    error: str | None = None,
    retry_at: datetime | None = None,
) -> None:
    """Upsert the company's last outcome (one row per company; attempts counts every check).
    not_started needs `retry_at` (its batch start); other outcomes follow retry_after()."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    if (outcome == NOT_STARTED) != (retry_at is not None):
        raise ValueError("retry_at is for not_started only, and not_started needs it")
    values = {
        "company_id": company_id,
        "outcome": outcome,
        "platform": platform.value if platform else None,
        "tenant": tenant,
        "checked_at": now,
        "retry_after": retry_at if retry_at is not None else retry_after(outcome, now, retry_days),
        "error": error[:MAX_ERROR] if error else None,
    }
    stmt = pg_insert(BoardCheck).values(**values)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_board_check_company_id",
        set_={
            **{k: stmt.excluded[k] for k in values if k != "company_id"},
            "attempts": BoardCheck.attempts + 1,
        },
    )
    session.execute(stmt)


def save_source(session: Session, company_id: int, platform: Platform, tenant: str) -> None:
    """A detected board becomes an active platform source (crawled by pipeline/startup_boards). The
    same board found again after going stale is made active again, its failure count reset; an
    active or blocked source is left as it is."""
    stmt = pg_insert(Source).values(
        company_id=company_id, kind="platform", platform=platform.value, tenant=tenant, status="active"
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_source_company_id_platform_tenant",
        set_={"status": "active", "failed_runs": 0, "blocked_reason": None},
        where=Source.status == SOURCE_STALE,
    )
    session.execute(stmt)
