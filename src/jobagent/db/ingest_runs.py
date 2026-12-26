"""Recorded steps (ingest_run): company-directory ingestions with their daily cadence and stop rule
(HLD §12), the YC job pages' host status, and run times (db/run_times). Every reader filters by name.

Functions take a Session and never commit. counts and error are counts and type/host only.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core.clock import aware, now_utc
from jobagent.db.models import IngestRun

RUNNING = "running"
OK = "ok"
FAILED = "failed"
BLOCKED = "blocked"
UNBLOCKED = "unblocked"
MAX_ERROR = 300
CADENCE_SLACK = timedelta(hours=2)  # a run a little early is still "a day later"


def start(session: Session, name: str) -> int:
    run = IngestRun(name=name, status=RUNNING)
    session.add(run)
    session.flush()
    return run.id


def finish(
    session: Session, run_id: int, status: str, counts: dict[str, Any], error: str | None = None
) -> None:
    run = session.get_one(IngestRun, run_id)
    run.status = status
    run.counts = counts
    run.error = error[:MAX_ERROR] if error else None
    run.finished_at = now_utc()
    session.flush()


def unblock(session: Session, name: str) -> None:
    """Clear a block on purpose (after I have checked the site): a marker row, so history stays."""
    run = IngestRun(name=name, status=UNBLOCKED, finished_at=now_utc())
    session.add(run)
    session.flush()


def is_blocked(session: Session, name: str) -> bool:
    """The latest finished row is "blocked" (an "unblocked" marker after it clears it)."""
    stmt = (
        select(IngestRun.status)
        .where(IngestRun.name == name, IngestRun.status != RUNNING)
        .order_by(IngestRun.started_at.desc(), IngestRun.id.desc())
        .limit(1)
    )
    return session.execute(stmt).scalar_one_or_none() == BLOCKED


def last_success(session: Session, name: str) -> datetime | None:
    stmt = select(IngestRun.started_at).where(IngestRun.name == name, IngestRun.status == OK)
    return session.execute(stmt.order_by(IngestRun.started_at.desc()).limit(1)).scalar_one_or_none()


def is_due(last_ok: datetime | None, now: datetime, cadence_hours: int) -> bool:
    """Due when there has been no success yet, or the last one is cadence_hours (less slack) old."""
    if last_ok is None:
        return True
    return aware(now) - aware(last_ok) >= timedelta(hours=cadence_hours) - CADENCE_SLACK
