"""Reply commands from my inbox ("draft 3", "skip 4 stack"), stored once per Gmail message.

raw_text is my own reply text: never logged. Functions take a Session and never commit.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobagent.core.clock import now_utc
from jobagent.db.models import Command

MAX_ERROR = 500


def record_command(session: Session, gmail_message_id: str, raw_text: str) -> bool:
    """Store a reply; True if new, False if this Gmail message was already recorded."""
    stmt = (
        insert(Command)
        .values(gmail_message_id=gmail_message_id, raw_text=raw_text)
        .on_conflict_do_nothing(constraint="uq_command_gmail_message_id")
        .returning(Command.id)
    )
    return session.execute(stmt).scalar_one_or_none() is not None


def pending_commands(session: Session) -> Sequence[Command]:
    """Recorded, not yet applied and not failed: oldest first."""
    stmt = select(Command).where(Command.applied_at.is_(None), Command.error.is_(None)).order_by(Command.id)
    return session.scalars(stmt).all()


def mark_applied(session: Session, command_id: int, parsed: Mapping[str, Any]) -> None:
    row = _get(session, command_id)
    row.parsed_json = dict(parsed)
    row.applied_at = now_utc()
    row.error = None
    session.flush()


def mark_failed(session: Session, command_id: int, error: str) -> None:
    """Record why a command could not be applied (a short, content-free reason)."""
    row = _get(session, command_id)
    row.error = error[:MAX_ERROR]
    session.flush()


def _get(session: Session, command_id: int) -> Command:
    row = session.get(Command, command_id)
    if row is None:
        raise KeyError(f"no command {command_id}")
    return row
