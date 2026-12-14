"""Startup boards in the database (found by board detection, Brick 23) and their crawl state.

Functions take a Session and never commit. Errors stored are type, host and status only.
"""

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.db import board_checks
from jobagent.db.models import Company, Job, Source
from jobagent.db.repo import ACTIVE, CONFIRMED, REGISTRY, STALE

BOARD_PLATFORMS = (core.Platform.GREENHOUSE, core.Platform.LEVER, core.Platform.ASHBY)
STALE_AFTER = 3  # consecutive gone / other-company runs before a board goes stale
BLOCKED = "blocked"
MAX_REASON = 300


@dataclass(frozen=True)
class StartupBoard:
    """One startup board to crawl. `company` carries every board of that company (filter and rank
    look companies up by slug), `config` is this one."""

    company: core.Company
    config: core.SourceConfig
    source_id: int


def boards(
    session: Session, registry_slugs: AbstractSet[str], *, with_state: bool = True
) -> tuple[list[StartupBoard], int]:
    """Active startup boards, oldest-crawled first (never crawled first, then by source id), and the
    number of companies skipped for a slug the core model rejects.

    Only confirmed Tier 1 Startups outside companies.yaml (their sources are mine). with_state=False
    (dry runs) reads no column added by migration 0012 and orders by source id: it works before 0012.
    """
    columns = [
        Source.id,
        Source.platform,
        Source.tenant,
        Company.slug,
        Company.name,
        Company.india_presence,
        Company.europe_presence,
        Company.us_transfer_path,
    ]
    order = (Source.last_crawled_at.asc().nulls_first(), Source.id) if with_state else (Source.id,)
    stmt = (
        select(*columns)
        .join(Company, Company.id == Source.company_id)
        .where(
            Source.status == ACTIVE,
            Source.platform.in_([p.value for p in BOARD_PLATFORMS]),
            Company.tier == core.Tier.T1_STARTUP.value,
            Company.review_status == CONFIRMED,
            or_(Company.source_list.is_(None), Company.source_list != REGISTRY),
        )
        .order_by(*order)
    )
    rows = [r for r in session.execute(stmt).all() if r.slug not in registry_slugs]
    configs: dict[str, list[core.SourceConfig]] = {}
    for r in rows:
        configs.setdefault(r.slug, []).append(
            core.SourceConfig(platform=core.Platform(r.platform), tenant=r.tenant)
        )
    companies: dict[str, core.Company | None] = {}
    for r in rows:
        if r.slug in companies:
            continue
        try:
            companies[r.slug] = core.Company(
                slug=r.slug,
                name=r.name,
                tier=core.Tier.T1_STARTUP,
                india_presence=r.india_presence,
                europe_presence=r.europe_presence,
                us_transfer_path=r.us_transfer_path,
                sources=configs[r.slug],
            )
        except ValidationError:
            companies[r.slug] = None
    out = []
    for r in rows:
        company = companies[r.slug]
        if company is not None:
            config = next(
                c for c in company.sources if (c.platform.value, c.tenant) == (r.platform, r.tenant)
            )
            out.append(StartupBoard(company, config, r.id))
    return out, sum(c is None for c in companies.values())


def record_crawled(session: Session, source_id: int, now: datetime, *, ok: bool) -> None:
    """A fetch that reached the board. ok (a good listing, empty included) resets the failure count;
    a transient error (timeout, 5xx) leaves it as it is."""
    values: dict[str, object] = {"last_crawled_at": now}
    if ok:
        values["failed_runs"] = 0
    session.execute(update(Source).where(Source.id == source_id).values(**values))


def record_failure(
    session: Session, board: StartupBoard, now: datetime, *, retry_days: int, error: str
) -> bool:
    """The board was gone (404/410) or lists another company. Returns True when this made it stale:
    STALE_AFTER runs in a row. Then the source stops being crawled, its active jobs go stale, and
    board_check says stale, so detection looks at the company again after retry_days."""
    failed = session.execute(
        update(Source)
        .where(Source.id == board.source_id)
        .values(failed_runs=Source.failed_runs + 1, last_crawled_at=now)
        .returning(Source.failed_runs)
    ).scalar_one()
    if failed < STALE_AFTER:
        return False
    session.execute(
        update(Source).where(Source.id == board.source_id).values(status=board_checks.SOURCE_STALE)
    )
    _close_jobs(session, board.source_id)
    board_checks.record(
        session,
        company_id_of(session, board.source_id),
        board_checks.STALE,
        now=now,
        retry_days=retry_days,
        platform=board.config.platform,
        tenant=board.config.tenant,
        error=error,
    )
    return True


def record_blocked(
    session: Session, board: StartupBoard, now: datetime, *, retry_days: int, error: str
) -> None:
    """A 403 or block: the source is blocked (never fetched again, no workarounds), its active jobs go
    stale, and board_check says blocked (no automatic retry: a block is for me to check)."""
    reason = f"{error} ({now.date().isoformat()})"[:MAX_REASON]
    session.execute(
        update(Source)
        .where(Source.id == board.source_id)
        .values(status=BLOCKED, blocked_reason=reason, last_crawled_at=now)
    )
    _close_jobs(session, board.source_id)
    board_checks.record(
        session,
        company_id_of(session, board.source_id),
        board_checks.BLOCKED,
        now=now,
        retry_days=retry_days,
        platform=board.config.platform,
        tenant=board.config.tenant,
        error=error,
    )


def company_id_of(session: Session, source_id: int) -> int:
    return session.execute(select(Source.company_id).where(Source.id == source_id)).scalar_one()


def _close_jobs(session: Session, source_id: int) -> None:
    session.execute(update(Job).where(Job.source_id == source_id, Job.status == ACTIVE).values(status=STALE))
