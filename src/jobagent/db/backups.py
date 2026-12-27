"""Backups in the database's own history (ingest_run), and the digest's warnings about them and about
storage.

Rows: "backup" (counts.kind = nightly | pre_migration, bytes, monthly), "restore_test", and "notice" (a
warning a digest carried: counts.key and counts.run). A row still "running" after an hour was killed: failed.

Clearing: a failed nightly backup is cleared only by a later good NIGHTLY one; a failed pre-migration one by
any later good backup, since the next migration may be months away.

Functions take a Session and never commit. Texts hold dates and sizes only.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.db import ingest_runs
from jobagent.db.models import IngestRun, Run
from jobagent.db.repo import DIGEST_FAILED

BACKUP = "backup"
RESTORE = "restore_test"
NOTICE = "notice"
NIGHTLY = "nightly"
PRE_MIGRATION = "pre_migration"

IST = ZoneInfo("Asia/Kolkata")
EVENING_HOUR = 12  # India: the evening timer run, not the morning one
RETRY_AFTER = timedelta(hours=24)
RESTORE_EVERY = timedelta(days=6, hours=12)
STUCK = timedelta(hours=1)
TOO_OLD = timedelta(hours=48)
RESTORE_OVERDUE = timedelta(days=9)  # the weekly test, plus its retries on the next two nights
LEVELS = (85, 70)  # percent of the storage limit, highest first
MB = 1024 * 1024
DEFAULT_LIMIT_MB = 1024  # Neon's Free plan: 1 GB

_REPO = "https://github.com/iamrahulsinghbhardwaj/job-finding-agent"
WORKFLOW_URL = f"{_REPO}/actions/workflows/backup.yml"
STORAGE_URL = f"{_REPO}#database-nearly-full"


@dataclass(frozen=True)
class Notice:
    key: str  # said once per key
    text: str


# --- the ledger --------------------------------------------------------------------------------------


def start(session: Session, name: str, kind: str | None = None) -> int:
    row_id = ingest_runs.start(session, name)
    if kind:
        session.get_one(IngestRun, row_id).counts = {"kind": kind}
        session.flush()
    return row_id


def finish(session: Session, row_id: int, *, error: str | None = None, **counts: Any) -> None:
    kept = session.get_one(IngestRun, row_id).counts
    status = ingest_runs.FAILED if error else ingest_runs.OK
    ingest_runs.finish(session, row_id, status, {**kept, **counts}, error)


def _rows(session: Session, name: str, kind: str | None = None) -> Sequence[IngestRun]:
    """Newest first."""
    stmt = select(IngestRun).where(IngestRun.name == name)
    if kind:
        stmt = stmt.where(IngestRun.counts["kind"].astext == kind)
    return session.scalars(stmt.order_by(IngestRun.started_at.desc(), IngestRun.id.desc()).limit(100)).all()


def _good(rows: Iterable[IngestRun]) -> datetime | None:
    return next((aware(r.started_at) for r in rows if r.status == ingest_runs.OK), None)


def _failed(rows: Iterable[IngestRun], now: datetime) -> datetime | None:
    """When the latest finished attempt began, if it failed; one that may still be running is skipped."""
    for row in rows:
        started = aware(row.started_at)
        if row.status == ingest_runs.RUNNING and now - started <= STUCK:
            continue
        return None if row.status == ingest_runs.OK else started
    return None


def backup_due(session: Session, now: datetime) -> bool:
    """Every evening; in the morning only when the last good nightly backup is over a day old."""
    if now.astimezone(IST).hour >= EVENING_HOUR:
        return True
    last = _good(_rows(session, BACKUP, NIGHTLY))
    return last is None or now - last > RETRY_AFTER


def restore_due(session: Session, now: datetime) -> bool:
    last = _good(_rows(session, RESTORE))
    return last is None or now - last > RESTORE_EVERY


def monthly_due(session: Session, now: datetime) -> bool:
    """No good nightly backup of this month (India) has gone to monthly/ yet: a missed 1st is made up."""
    stmt = select(IngestRun.id).where(
        IngestRun.name == BACKUP,
        IngestRun.status == ingest_runs.OK,
        IngestRun.counts["monthly"].astext == month(now),
    )
    return session.scalars(stmt.limit(1)).first() is None


def month(now: datetime) -> str:
    return f"{now.astimezone(IST):%Y-%m}"


# --- warnings ----------------------------------------------------------------------------------------


def notices(session: Session, now: datetime, limit_mb: int = DEFAULT_LIMIT_MB) -> list[Notice]:
    """What the next digest should say: at most one line about backups a day, and one about storage a month
    for each level."""
    found = [backup_notice(session, now), storage_notice(size_bytes(session), limit_mb, now)]
    return [n for n in found if n is not None and not _said(session, n.key)]


def backup_notice(session: Session, now: datetime) -> Notice | None:
    text = _backup_text(session, now) or _restore_text(session, now)
    return Notice(f"backup:{now.astimezone(IST):%Y-%m-%d}", text) if text else None


def _backup_text(session: Session, now: datetime) -> str | None:
    action = f"Open {WORKFLOW_URL} and tap Run workflow."
    nightly = _rows(session, BACKUP, NIGHTLY)
    before = _rows(session, BACKUP, PRE_MIGRATION)
    good_nightly = _good(nightly)
    newest = max((g for g in (good_nightly, _good(before)) if g), default=None)
    failed = [f for f in [_failed(nightly, now)] if f]
    failed += [f for f in [_failed(before, now)] if f and (newest is None or newest < f)]
    if failed:
        rest = f"The newest good one is from {_when(newest)}." if newest else "There is no good one yet."
        return f"The database backup on {_when(max(failed))} failed. {rest} {action}"
    if good_nightly is None:
        return f"There is no nightly database backup yet. {action}"
    if now - good_nightly > TOO_OLD:
        return f"The newest nightly database backup is over 2 days old ({_when(good_nightly)}). {action}"
    return None


def _restore_text(session: Session, now: datetime) -> str | None:
    action = f'Open {WORKFLOW_URL} and tap Run workflow, with "restore test" ticked.'
    rows = _rows(session, RESTORE)
    failed = _failed(rows, now)
    if failed:
        return f"The weekly restore test on {_when(failed)} failed: the backups may not be usable. {action}"
    last = _good(rows)
    since = last or _first_good_nightly(session)
    if since is None or now - since <= RESTORE_OVERDUE:
        return None
    if last is None:
        return f"No database backup has been test-restored yet. {action}"
    return f"The database backups have not been test-restored since {_when(last)}. {action}"


def _first_good_nightly(session: Session) -> datetime | None:
    stmt = select(func.min(IngestRun.started_at)).where(
        IngestRun.name == BACKUP,
        IngestRun.status == ingest_runs.OK,
        IngestRun.counts["kind"].astext == NIGHTLY,
    )
    first = session.execute(stmt).scalar_one_or_none()
    return aware(first) if first else None


def _when(at: datetime) -> str:
    return f"{at.astimezone(IST):%-d %b, %H:%M}"


def size_bytes(session: Session) -> int:
    return session.execute(select(func.pg_database_size(func.current_database()))).scalar_one()


def size_line(size: int, limit_mb: int) -> str:
    """For the run summary."""
    return f"database: {size / MB:,.0f} MB of {limit_mb:,} MB ({_percent(size, limit_mb)}%)"


def storage_notice(size: int, limit_mb: int, now: datetime) -> Notice | None:
    percent = _percent(size, limit_mb)
    level = next((level for level in LEVELS if percent >= level), None)
    if level is None:
        return None
    text = (
        f"The database uses {size / MB:,.0f} MB of its {limit_mb:,} MB ({percent}%). At 100% it stops saving "
        f"new jobs. What to do: {STORAGE_URL}"
    )
    return Notice(f"storage:{level}:{month(now)}", text)


def _percent(size: int, limit_mb: int) -> int:
    return size * 100 // (limit_mb * MB)


def mark_said(session: Session, keys: Iterable[str], run_id: int) -> None:
    """Record, before sending, that this run's digest carries these warnings."""
    for key in keys:
        row_id = ingest_runs.start(session, NOTICE)
        ingest_runs.finish(session, row_id, ingest_runs.OK, {"key": key, "run": run_id})


def _said(session: Session, key: str) -> bool:
    """A digest that was sent, or may have been, carried it; a failed send says it again."""
    runs = session.scalars(
        select(IngestRun.counts["run"].as_integer()).where(
            IngestRun.name == NOTICE, IngestRun.counts["key"].astext == key
        )
    ).all()
    stmt = select(Run.id).where(
        Run.id.in_(runs), Run.digest_status.is_not(None), Run.digest_status != DIGEST_FAILED
    )
    return bool(runs) and session.scalars(stmt.limit(1)).first() is not None
