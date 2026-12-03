"""db/signals against the test database: one row per event, per kind."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobagent.core.clock import NaiveDatetimeError
from jobagent.db import signals
from jobagent.db.models import Signal
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import NOW, startup

pytestmark = needs_db


def count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Signal)) or 0


def test_team_growth_counts_the_size_reached_once(session: Session) -> None:
    company = startup(session)
    # 12 -> 20 detected on two different days: one signal
    assert signals.add_signal(session, company_id=company, kind="team_growth", occurred_at=NOW, new_size=20)
    later = NOW + timedelta(days=3)
    assert not signals.add_signal(
        session, company_id=company, kind="team_growth", occurred_at=later, new_size=20
    )
    assert count(session) == 1
    # later reaching 30: a second signal
    much_later = NOW + timedelta(days=40)
    assert signals.add_signal(
        session, company_id=company, kind="team_growth", occurred_at=much_later, new_size=30
    )
    keys = session.scalars(select(Signal.dedupe_key).order_by(Signal.id)).all()
    assert keys == ["to:20", "to:30"]


def test_each_kind_dedupes_on_its_own_key(session: Session) -> None:
    company = startup(session)
    add = lambda **kw: signals.add_signal(session, company_id=company, occurred_at=NOW, **kw)  # noqa: E731
    assert add(kind="new_batch", batch="W26")
    assert not add(kind="new_batch", batch="W26")
    assert add(kind="new_role", job_id="j1")
    assert add(kind="new_role", job_id="j2")
    assert add(kind="first_eng_post", job_id="j1")  # same job id, other kind: separate
    url = "https://example.com/seed"
    assert add(kind="funding", url=url)
    assert not add(kind="funding", url=url, detail="seen again")
    assert count(session) == 5


def test_same_event_at_two_companies_is_two_signals(session: Session) -> None:
    a, b = startup(session, "a"), startup(session, "b")
    assert signals.add_signal(session, company_id=a, kind="new_batch", occurred_at=NOW, batch="W26")
    assert signals.add_signal(session, company_id=b, kind="new_batch", occurred_at=NOW, batch="W26")


def test_database_refuses_bad_kind_and_null_key(session: Session) -> None:
    company = startup(session)
    for sql in (
        "INSERT INTO signal (company_id, kind, occurred_at, dedupe_key) VALUES (:c, 'blog', now(), 'k')",
        "INSERT INTO signal (company_id, kind, occurred_at, dedupe_key) VALUES (:c, 'funding', now(), NULL)",
    ):
        with pytest.raises(IntegrityError), session.begin_nested():
            session.execute(text(sql), {"c": company})


def test_recent_signals_newest_first_and_naive_refused(session: Session) -> None:
    a, b = startup(session, "a"), startup(session, "b")
    signals.add_signal(
        session, company_id=a, kind="new_batch", occurred_at=NOW - timedelta(days=60), batch="S25"
    )
    signals.add_signal(
        session, company_id=a, kind="new_role", occurred_at=NOW - timedelta(days=2), job_id="1"
    )
    signals.add_signal(
        session, company_id=b, kind="new_role", occurred_at=NOW - timedelta(days=1), job_id="2"
    )
    recent = signals.recent_signals(session, NOW - timedelta(days=30))
    assert [(s.company_id, s.dedupe_key) for s in recent] == [(b, "2"), (a, "1")]
    assert [s.dedupe_key for s in signals.recent_signals(session, NOW - timedelta(days=30), a)] == ["1"]
    with pytest.raises(NaiveDatetimeError):
        signals.recent_signals(session, NOW.replace(tzinfo=None))
    with pytest.raises(NaiveDatetimeError):
        signals.add_signal(
            session, company_id=a, kind="new_batch", occurred_at=NOW.replace(tzinfo=None), batch="X"
        )
