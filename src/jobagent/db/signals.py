"""Signals: things that happened at a company (HLD §6), feeding Hot signals and suggestions.

Each signal has a dedupe_key built per kind, so re-reading a source never stores it twice:

| kind                    | dedupe_key            | one signal per ...                       |
| ----------------------- | --------------------- | ---------------------------------------- |
| new_batch               | the batch, "W26"      | batch                                    |
| first_eng_post, new_role| the source's job id   | job posting                              |
| team_growth             | "to:<new size>"       | size reached (12->20 seen twice = one)   |
| funding, launch         | the URL               | announcement                             |

Team size history (company_size) lives here too: team_growth reads the size stored 30+ days ago.

Functions take a Session and never commit (the caller owns the transaction).
"""

from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.db.models import CompanySize, Signal

NEW_BATCH = "new_batch"
FIRST_ENG_POST = "first_eng_post"
TEAM_GROWTH = "team_growth"
NEW_ROLE = "new_role"
FUNDING = "funding"
LAUNCH = "launch"
KINDS = (NEW_BATCH, FIRST_ENG_POST, TEAM_GROWTH, NEW_ROLE, FUNDING, LAUNCH)


class SignalError(ValueError):
    """A signal is missing what its kind needs for a dedupe key, or has an unknown kind."""


def dedupe_key(
    kind: str,
    *,
    batch: str | None = None,
    job_id: str | None = None,
    new_size: int | None = None,
    url: str | None = None,
) -> str:
    """The key that makes one event one row (see the module table)."""
    if kind == NEW_BATCH:
        return _required(kind, "batch", batch)
    if kind in (FIRST_ENG_POST, NEW_ROLE):
        return _required(kind, "job_id", job_id)
    if kind == TEAM_GROWTH:
        if new_size is None or new_size < 1:
            raise SignalError(f"{kind} needs new_size (the team size reached)")
        return f"to:{new_size}"
    if kind in (FUNDING, LAUNCH):
        return _required(kind, "url", url)
    raise SignalError(f"unknown signal kind {kind!r}")


def _required(kind: str, name: str, value: str | None) -> str:
    if value is None or not value.strip():
        raise SignalError(f"{kind} needs {name}")
    return value.strip()


def add_signal(
    session: Session,
    *,
    company_id: int,
    kind: str,
    occurred_at: datetime,
    detail: str | None = None,
    url: str | None = None,
    batch: str | None = None,
    job_id: str | None = None,
    new_size: int | None = None,
) -> bool:
    """Store a signal; True if it is new, False if this event was already stored."""
    key = dedupe_key(kind, batch=batch, job_id=job_id, new_size=new_size, url=url)
    stmt = (
        insert(Signal)
        .values(
            company_id=company_id,
            kind=kind,
            occurred_at=aware(occurred_at, "occurred_at"),
            detail=detail,
            url=url,
            dedupe_key=key,
        )
        .on_conflict_do_nothing(constraint="uq_signal_company_id_kind_dedupe_key")
        .returning(Signal.id)
    )
    return session.execute(stmt).scalar_one_or_none() is not None


def stored_keys(session: Session, kind: str) -> set[tuple[int, str]]:
    """(company id, dedupe key) of every stored signal of this kind."""
    rows = session.execute(select(Signal.company_id, Signal.dedupe_key).where(Signal.kind == kind))
    return {(r.company_id, r.dedupe_key) for r in rows}


def recent_signals(session: Session, since: datetime, company_id: int | None = None) -> Sequence[Signal]:
    """Signals that occurred at or after `since`, newest first."""
    stmt = select(Signal).where(Signal.occurred_at >= aware(since, "since"))
    if company_id is not None:
        stmt = stmt.where(Signal.company_id == company_id)
    return session.scalars(stmt.order_by(Signal.occurred_at.desc(), Signal.id.desc())).all()


def record_team_size(
    session: Session, company_id: int, size: int, observed_at: datetime | None = None
) -> bool:
    """Store a team size if it differs from the latest stored one (first sight included); True if stored.
    observed_at defaults to the database's now()."""
    last = session.execute(
        select(CompanySize.team_size)
        .where(CompanySize.company_id == company_id)
        .order_by(CompanySize.observed_at.desc(), CompanySize.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if last == size:
        return False
    values: dict[str, object] = {"company_id": company_id, "team_size": size}
    if observed_at is not None:
        values["observed_at"] = aware(observed_at, "observed_at")
    session.execute(insert(CompanySize).values(**values))
    return True


def record_team_sizes(session: Session, sizes: Mapping[int, int]) -> int:
    """record_team_size for many companies (company id -> size) in two statements; how many were stored."""
    if not sizes:
        return 0
    latest = session.execute(
        select(CompanySize.company_id, CompanySize.team_size)
        .where(CompanySize.company_id.in_(sizes))
        .ext(distinct_on(CompanySize.company_id))
        .order_by(CompanySize.company_id, CompanySize.observed_at.desc(), CompanySize.id.desc())
    )
    stored = {r.company_id: r.team_size for r in latest}
    changed = [
        {"company_id": company_id, "team_size": size}
        for company_id, size in sizes.items()
        if stored.get(company_id) != size
    ]
    if changed:
        session.execute(insert(CompanySize).values(changed))
    return len(changed)


def sizes_at(session: Session, at: datetime) -> dict[int, tuple[int, datetime]]:
    """company id -> (team size, observed_at) of the latest stored size at or before `at`."""
    stmt = (
        select(CompanySize.company_id, CompanySize.team_size, CompanySize.observed_at)
        .where(CompanySize.observed_at <= aware(at, "at"))
        .order_by(CompanySize.company_id, CompanySize.observed_at.desc(), CompanySize.id.desc())
    )
    latest: dict[int, tuple[int, datetime]] = {}
    for r in session.execute(stmt):
        latest.setdefault(r.company_id, (r.team_size, r.observed_at))  # the first row is the latest
    return latest
