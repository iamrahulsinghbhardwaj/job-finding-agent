"""Signals: things that happened at a company (HLD §6), feeding Hot signals and suggestions.

Each signal has a dedupe_key built per kind, so re-reading a source never stores it twice:

| kind                    | dedupe_key            | one signal per ...                       |
| ----------------------- | --------------------- | ---------------------------------------- |
| new_batch               | the batch, "W26"      | batch                                    |
| first_eng_post, new_role| the source's job id   | job posting                              |
| team_growth             | "to:<new size>"       | size reached (12->20 seen twice = one)   |
| funding, launch         | the URL               | announcement                             |

Functions take a Session and never commit (the caller owns the transaction).
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.db.models import Signal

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


def recent_signals(session: Session, since: datetime, company_id: int | None = None) -> Sequence[Signal]:
    """Signals that occurred at or after `since`, newest first."""
    stmt = select(Signal).where(Signal.occurred_at >= aware(since, "since"))
    if company_id is not None:
        stmt = stmt.where(Signal.company_id == company_id)
    return session.scalars(stmt.order_by(Signal.occurred_at.desc(), Signal.id.desc())).all()
