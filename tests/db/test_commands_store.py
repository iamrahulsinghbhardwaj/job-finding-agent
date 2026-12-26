"""db/commands against the test database: one row per Gmail message."""

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from jobagent.db import commands, repo
from jobagent.db.models import Command, Run
from tests.db.conftest import needs_db

pytestmark = needs_db


def test_a_reply_is_recorded_once(session: Session) -> None:
    assert commands.record_command(session, "gm-1", "draft 3")
    assert not commands.record_command(session, "gm-1", "draft 3")
    assert commands.record_command(session, "gm-2", "skip 4 stack")
    assert commands.handled_ids(session, ["gm-1", "gm-2", "gm-3"]) == {"gm-1", "gm-2"}


def test_applied_and_failed_are_unreported_until_a_digest_carries_them(session: Session) -> None:
    first = commands.record_command(session, "gm-1", "draft 3")
    second = commands.record_command(session, "gm-2", "dance 9")
    ignored = commands.record_command(session, "gm-3", "")
    assert first
    assert second
    assert ignored
    assert commands.unreported(session) == []  # nothing to tell yet
    commands.mark_applied(session, first, {"verb": "draft", "number": 3})
    commands.mark_failed(session, second, "unknown verb " + "x" * 600)
    assert [c.id for c in commands.unreported(session)] == [first, second]

    run_id = repo.start_run(session)
    commands.mark_reported(session, [first, second], run_id)
    for state, waiting in ((repo.DIGEST_SENDING, 0), (repo.DIGEST_FAILED, 2), (repo.DIGEST_SENT, 0)):
        session.execute(update(Run).where(Run.id == run_id).values(digest_status=state))
        assert len(commands.unreported(session)) == waiting
    applied = session.get(Command, first)
    failed = session.get(Command, second)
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


def test_three_failed_readings_in_a_row_warn(session: Session) -> None:
    for ok, warns in (
        (False, False),
        (False, False),
        (True, False),
        (False, False),
        (False, False),
        (False, True),
    ):
        commands.record_reading(session, ok=ok, counts={}, error=None if ok else "MailError")
        assert (commands.reading_warning(session) is not None) is warns
    commands.record_reading(session, ok=True, counts={})
    assert commands.reading_warning(session) is None
