"""Replies to a digest ("draft 3", "skip 4 stack"): one row per Gmail message, with its results.

A row is written in the same transaction as what its commands changed (pipeline/commands), so a crash leaves
nothing and the next run applies the reply whole. The next digest shows the results: a reply counts as
reported while the run that carried it is "sent" or "sending"; after a failed send it is shown again.

Each reading of the inbox is an ingest_run row named "reply_commands": FAILED_WARN_AFTER failures in a row
put a warning in the digest.

raw_text and parsed_json are private: never logged. Functions take a Session and never commit.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobagent.core.clock import now_utc
from jobagent.db import ingest_runs, repo
from jobagent.db.models import Command, IngestRun, Run

MAX_ERROR = 500
INGEST_NAME = "reply_commands"
FAILED_WARN_AFTER = 3


def record_command(session: Session, gmail_message_id: str, raw_text: str) -> int | None:
    """Store a reply; its row id, or None if this Gmail message was already recorded."""
    stmt = (
        insert(Command)
        .values(gmail_message_id=gmail_message_id, raw_text=raw_text)
        .on_conflict_do_nothing(constraint="uq_command_gmail_message_id")
        .returning(Command.id)
    )
    return session.execute(stmt).scalar_one_or_none()


def handled_ids(session: Session, gmail_message_ids: Iterable[str]) -> set[str]:
    """Which of these Gmail messages are already recorded."""
    stmt = select(Command.gmail_message_id).where(Command.gmail_message_id.in_(list(gmail_message_ids)))
    return set(session.scalars(stmt))


def mark_applied(session: Session, command_id: int, parsed: Mapping[str, Any]) -> None:
    row = _get(session, command_id)
    row.parsed_json = dict(parsed)
    row.applied_at = now_utc()
    row.error = None
    session.flush()


def mark_failed(session: Session, command_id: int, error: str) -> None:
    """Record why a whole reply was refused (a short reason without any of its text)."""
    row = _get(session, command_id)
    row.error = error[:MAX_ERROR]
    session.flush()


def unreported(session: Session) -> Sequence[Command]:
    """Replies with something to tell me that no digest has carried yet, oldest first."""
    delivered = select(Run.id).where(Run.digest_status.in_((repo.DIGEST_SENT, repo.DIGEST_SENDING)))
    stmt = (
        select(Command)
        .where(
            or_(Command.applied_at.is_not(None), Command.error.is_not(None)),
            or_(Command.reported_run_id.is_(None), Command.reported_run_id.not_in(delivered)),
        )
        .order_by(Command.id)
    )
    return session.scalars(stmt).all()


def mark_reported(session: Session, command_ids: Iterable[int], run_id: int) -> None:
    ids = list(command_ids)
    if ids:
        session.execute(update(Command).where(Command.id.in_(ids)).values(reported_run_id=run_id))


def record_reading(session: Session, *, ok: bool, counts: dict[str, int], error: str | None = None) -> None:
    """One run's reading of the inbox. counts and error are safe for logs."""
    row_id = ingest_runs.start(session, INGEST_NAME)
    ingest_runs.finish(session, row_id, ingest_runs.OK if ok else ingest_runs.FAILED, counts, error)


def reading_warning(session: Session) -> str | None:
    """The digest's warning once the last FAILED_WARN_AFTER readings all failed."""
    latest = session.scalars(
        select(IngestRun.status)
        .where(IngestRun.name == INGEST_NAME, IngestRun.status != ingest_runs.RUNNING)
        .order_by(IngestRun.started_at.desc(), IngestRun.id.desc())
        .limit(FAILED_WARN_AFTER)
    ).all()
    if len(latest) < FAILED_WARN_AFTER or any(status != ingest_runs.FAILED for status in latest):
        return None
    return (
        f"Your reply commands could not all be read in the last {FAILED_WARN_AFTER} runs or more. Those not "
        "applied yet are tried again in every run, for 14 days after you sent them."
    )


def _get(session: Session, command_id: int) -> Command:
    row = session.get(Command, command_id)
    if row is None:
        raise KeyError(f"no command {command_id}")
    return row
