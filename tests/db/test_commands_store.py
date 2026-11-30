"""db/commands against the test database: one row per Gmail message."""

import pytest
from sqlalchemy.orm import Session

from jobagent.db import commands
from jobagent.db.models import Command
from tests.db.conftest import needs_db

pytestmark = needs_db


def test_a_reply_is_recorded_once(session: Session) -> None:
    assert commands.record_command(session, "gm-1", "draft 3")
    assert not commands.record_command(session, "gm-1", "draft 3")
    assert commands.record_command(session, "gm-2", "skip 4 stack")
    assert [c.gmail_message_id for c in commands.pending_commands(session)] == ["gm-1", "gm-2"]


def test_applied_and_failed_leave_the_pending_list(session: Session) -> None:
    commands.record_command(session, "gm-1", "draft 3")
    commands.record_command(session, "gm-2", "dance 9")
    first, second = commands.pending_commands(session)
    commands.mark_applied(session, first.id, {"verb": "draft", "number": 3})
    commands.mark_failed(session, second.id, "unknown verb " + "x" * 600)
    assert commands.pending_commands(session) == []
    applied = session.get(Command, first.id)
    failed = session.get(Command, second.id)
    assert applied is not None
    assert failed is not None
    assert applied.parsed_json == {"verb": "draft", "number": 3}
    assert applied.applied_at is not None
    assert applied.applied_at.tzinfo is not None
    assert failed.error is not None
    assert len(failed.error) == commands.MAX_ERROR
    assert failed.applied_at is None


def test_unknown_command_id_raises(session: Session) -> None:
    with pytest.raises(KeyError):
        commands.mark_applied(session, 999_999, {})
