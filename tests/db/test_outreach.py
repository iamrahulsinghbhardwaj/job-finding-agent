"""db/outreach against the test database: the state machine, one open row, cool-off, draft cap."""

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobagent.core.clock import NaiveDatetimeError
from jobagent.db import outreach
from jobagent.db.outreach import (
    CLOSED,
    DRAFTED,
    FOLLOWED_UP,
    REPLIED,
    SENT,
    SUGGESTED,
    TRANSITIONS,
    OutreachError,
)
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import NOW, startup

pytestmark = needs_db
NAIVE = NOW.replace(tzinfo=None)


def walk(session: Session, company: int, *path: str) -> int:
    row = outreach.suggest(session, company, now=NOW)
    for i, status in enumerate(path, start=1):
        outreach.advance(session, row.id, status, now=NOW + timedelta(hours=i))
    return row.id


# --- the state machine ---------------------------------------------------------------------------


def test_the_happy_path_records_each_draft_time(session: Session) -> None:
    row_id = walk(session, startup(session), DRAFTED, SENT, FOLLOWED_UP, REPLIED)
    row = outreach.open_outreach(session, startup(session))
    assert row is not None
    assert (row.id, row.status) == (row_id, REPLIED)
    assert row.drafted_at == NOW + timedelta(hours=1)
    assert row.followed_up_at == NOW + timedelta(hours=3)
    assert row.last_action_at == NOW + timedelta(hours=4)


ALL = (SUGGESTED, DRAFTED, SENT, FOLLOWED_UP, REPLIED)
PATHS = {SUGGESTED: (), DRAFTED: (DRAFTED,), SENT: (DRAFTED, SENT), FOLLOWED_UP: (DRAFTED, SENT, FOLLOWED_UP)}
PATHS[REPLIED] = (DRAFTED, SENT, REPLIED)


@pytest.mark.parametrize("start", ALL)
@pytest.mark.parametrize("target", ALL)
def test_every_move_is_allowed_or_refused_as_the_table_says(
    session: Session, start: str, target: str
) -> None:
    row_id = walk(session, startup(session), *PATHS[start])
    later = NOW + timedelta(days=1)
    if target in TRANSITIONS[start]:
        assert outreach.advance(session, row_id, target, now=later).status == target
    else:
        with pytest.raises(OutreachError, match="not allowed"):
            outreach.advance(session, row_id, target, now=later)


def test_closing_goes_through_close_with_a_cool_off(session: Session) -> None:
    company = startup(session)
    row_id = walk(session, company, DRAFTED)
    with pytest.raises(OutreachError, match="use close"):
        outreach.advance(session, row_id, CLOSED, now=NOW)
    row = outreach.close(session, row_id, now=NOW)
    assert row.status == CLOSED
    assert row.cool_off_until == NOW + timedelta(days=60)
    with pytest.raises(OutreachError, match="already closed"):
        outreach.close(session, row_id, now=NOW)
    with pytest.raises(OutreachError, match="not allowed"):
        outreach.advance(session, row_id, DRAFTED, now=NOW)


def test_advance_keeps_draft_id_and_brief(session: Session) -> None:
    row_id = walk(session, startup(session))
    row = outreach.advance(session, row_id, DRAFTED, now=NOW, gmail_draft_id="r-1", brief={"angle": "infra"})
    assert (row.gmail_draft_id, row.brief_json) == ("r-1", {"angle": "infra"})


# --- one open row, cool-off, unreviewed ----------------------------------------------------------


def test_second_open_row_refused_by_code_and_by_the_database(session: Session) -> None:
    company = startup(session)
    walk(session, company)
    with pytest.raises(OutreachError, match="already has an open"):
        outreach.suggest(session, company, now=NOW)
    insert = text("INSERT INTO outreach (company_id, status, last_action_at) VALUES (:c, 'drafted', now())")
    with pytest.raises(IntegrityError, match="uq_outreach_open_company"), session.begin_nested():
        session.execute(insert, {"c": company})
    closed = text("INSERT INTO outreach (company_id, status, last_action_at) VALUES (:c, 'closed', now())")
    session.execute(closed, {"c": company})  # closed rows are history: any number allowed


def test_cool_off_blocks_a_new_suggestion_until_it_ends(session: Session) -> None:
    company = startup(session)
    outreach.close(session, walk(session, company), now=NOW)
    assert outreach.cooling_off(session, NOW + timedelta(days=59)) == {company}
    with pytest.raises(OutreachError, match="cool-off"):
        outreach.suggest(session, company, now=NOW + timedelta(days=59))
    assert outreach.cooling_off(session, NOW + timedelta(days=60)) == set()
    again = outreach.suggest(session, company, now=NOW + timedelta(days=60))
    assert again.status == SUGGESTED
    assert len(outreach.history(session, company)) == 2


def test_unreviewed_and_unknown_companies_are_never_suggested(session: Session) -> None:
    unreviewed = startup(session, "found", source="vc:a16z")
    with pytest.raises(OutreachError, match="unreviewed"):
        outreach.suggest(session, unreviewed, now=NOW)
    with pytest.raises(OutreachError, match="no company"):
        outreach.suggest(session, 999_999, now=NOW)


# --- the daily draft cap -------------------------------------------------------------------------


def test_drafts_since_counts_first_drafts_and_follow_ups(session: Session) -> None:
    a, b, c = startup(session, "a"), startup(session, "b"), startup(session, "c")
    walk(session, a, DRAFTED, SENT, FOLLOWED_UP)  # draft at +1h, follow-up at +3h: two drafts
    walk(session, b, DRAFTED)  # one draft at +1h
    walk(session, c)  # suggested only: no draft
    assert outreach.drafts_since(session, NOW) == 3
    assert outreach.drafts_since(session, NOW + timedelta(hours=2)) == 1  # only a's follow-up
    assert outreach.drafts_since(session, NOW + timedelta(hours=4)) == 0


def test_old_drafts_outside_the_window_do_not_count(session: Session) -> None:
    company = startup(session)
    row_id = walk(session, company)
    outreach.advance(session, row_id, DRAFTED, now=NOW - timedelta(days=8))
    outreach.advance(session, row_id, SENT, now=NOW - timedelta(days=8))
    outreach.advance(session, row_id, FOLLOWED_UP, now=NOW - timedelta(hours=1))  # the follow-up, today
    assert outreach.drafts_since(session, NOW - timedelta(days=1)) == 1


# --- naive datetimes -----------------------------------------------------------------------------


def test_naive_datetimes_raise(session: Session) -> None:
    company = startup(session)
    with pytest.raises(NaiveDatetimeError):
        outreach.suggest(session, company, now=NAIVE)
    row_id = walk(session, company)
    with pytest.raises(NaiveDatetimeError):
        outreach.advance(session, row_id, DRAFTED, now=NAIVE)
    with pytest.raises(NaiveDatetimeError):
        outreach.close(session, row_id, now=NAIVE)
    with pytest.raises(NaiveDatetimeError):
        outreach.drafts_since(session, NAIVE)
    with pytest.raises(NaiveDatetimeError):
        outreach.cooling_off(session, NAIVE)
