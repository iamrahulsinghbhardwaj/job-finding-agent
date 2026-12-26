"""The slow-run warning over several runs (skipped unless TEST_DATABASE_URL is set)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core.timing import SETUP_SECONDS, StepTimer
from jobagent.db import run_times
from jobagent.db.models import IngestRun, Run
from jobagent.digest.render import render_digest, render_text
from jobagent.digest.select import Digest
from jobagent.jobs import run as run_job
from tests.db.conftest import needs_db

pytestmark = needs_db

NOW = datetime(2026, 12, 26, 12, 30, tzinfo=UTC)  # 18:00 IST


def clock_at(elapsed: float, row_id: int | None = 0, step: str = "crawl store") -> run_times.RunClock:
    """A run whose limit clock (setup included) shows `elapsed` seconds."""
    times = iter([0.0])
    timer = StepTimer(lambda: next(times, elapsed - SETUP_SECONDS))
    timer.steps[step] = 370
    return run_times.RunClock(timer, row_id)


def row(
    session: Session,
    started: datetime,
    seconds: int | None,
    *,
    warned: bool = False,
    step: str = "yc directory",
) -> int:
    """An earlier run; seconds None: it never finished."""
    item = IngestRun(name=run_times.NAME, started_at=started, status="running")
    if seconds is not None:
        item.status = "ok"
        item.finished_at = started + timedelta(seconds=seconds)
        item.counts = {"seconds": seconds, "slowest": step, "slowest_seconds": 340, "warned": warned}
    session.add(item)
    session.flush()
    return item.id


def sent(session: Session, attempted: datetime) -> None:
    session.add(Run(digest_status="sent", digest_attempted_at=attempted, digest_sent_at=attempted))
    session.flush()


def warn(session: Session, clock: run_times.RunClock | None = None, now: datetime = NOW) -> str | None:
    return run_times.warning(session, clock or clock_at(400), now)


def ago(**kwargs: float) -> datetime:
    return NOW - timedelta(**kwargs)


@pytest.mark.parametrize(("elapsed", "warns"), [(15 * 60 + 59, False), (16 * 60 + 1, True)])
def test_this_run_warns_past_16_minutes(session: Session, elapsed: float, warns: bool) -> None:
    clock = clock_at(elapsed)
    text = warn(session, clock)
    assert clock.warned is warns
    assert text == (
        "This run used about 16 of its 20 minutes. A run that reaches 20 is stopped and may send no email. "
        "Slowest step: saving jobs from company boards (6 min)."
        if warns
        else None
    )


def test_a_slow_run_without_an_email_is_in_the_next_one_once(session: Session) -> None:
    sent(session, ago(hours=24))
    row(session, ago(hours=11), 1010)
    assert warn(session) == (
        "The run on 26 Dec, 07:00 took about 17 of its 20 minutes. "
        "Slowest step: reading the YC directory (6 min)."
    )
    sent(session, ago(minutes=1))
    assert warn(session, now=NOW + timedelta(hours=12)) is None


def test_a_killed_run_is_reported_with_its_log_once(session: Session) -> None:
    sent(session, ago(hours=24))
    row(session, ago(hours=11), None)
    text = warn(session)
    assert text == f"The run on 26 Dec, 07:00 did not finish. Find it in the run list: {run_times.LOG_URL}"
    sent(session, ago(minutes=1))
    assert warn(session, now=NOW + timedelta(hours=12)) is None


def test_a_young_unfinished_row_waits_for_the_next_email(session: Session) -> None:
    sent(session, ago(hours=24))
    row(session, ago(minutes=10), None)  # may still be running
    assert warn(session) is None
    sent(session, NOW)
    assert "did not finish" in (warn(session, now=NOW + timedelta(hours=12)) or "")
    sent(session, NOW + timedelta(hours=12))
    assert warn(session, now=NOW + timedelta(hours=24)) is None


def test_a_run_that_warned_about_itself_is_not_repeated(session: Session) -> None:
    row(session, ago(hours=12), 1000, warned=True)
    sent(session, ago(hours=12) + timedelta(seconds=980))
    assert warn(session) is None


def test_a_run_slow_only_after_its_digest_is_reported_once(session: Session) -> None:
    row(session, ago(hours=12), 970)
    sent(session, ago(hours=12) + timedelta(seconds=950))
    assert "took about 16" in (warn(session) or "")
    sent(session, NOW)
    assert warn(session, now=NOW + timedelta(hours=12)) is None


def test_a_warning_whose_email_failed_is_given_again(session: Session) -> None:
    sent(session, ago(hours=24))
    row(session, ago(hours=12), 1000, warned=True)
    session.add(Run(digest_status="failed", digest_attempted_at=ago(hours=12) + timedelta(seconds=980)))
    session.flush()
    assert "took about 17" in (warn(session) or "")


def test_a_later_reconcile_does_not_hide_a_killed_run(session: Session) -> None:
    """Run A stopped mid-send and is settled as sent now; run B, killed between them, is still reported."""
    session.add(Run(digest_status="sent", digest_attempted_at=ago(hours=24), digest_sent_at=NOW))
    row(session, ago(hours=12), None)
    assert "26 Dec, 06:00 did not finish" in (warn(session) or "")


def test_one_line_for_several_runs_most_serious_first(session: Session) -> None:
    sent(session, ago(hours=72))
    row(session, ago(hours=48), 1000)
    row(session, ago(hours=36), None)
    row(session, ago(hours=24), 400)  # fast: not counted
    text = warn(session, clock_at(1000)) or ""
    assert text.startswith("The run on 25 Dec, 06:00 did not finish.")
    assert text.endswith("(And 2 more slow or unfinished since the last email.)")


def test_a_dry_run_never_warns_about_itself_or_leaves_a_row(session: Session) -> None:
    clock = clock_at(1190, row_id=None)
    assert warn(session, clock) is None
    run_times.finish(session, clock)
    assert session.scalars(select(IngestRun).where(IngestRun.name == run_times.NAME)).all() == []


def test_start_and_finish_record_counts_only(session: Session) -> None:
    clock = clock_at(1000, None)
    run_job.start_clock(session, clock)
    row_id = clock.row_id
    assert row_id is not None
    assert warn(session, clock) is not None  # its own running row is not "did not finish"
    lines = run_job.finish_clock(session, clock)
    assert len(lines) == 1
    assert lines[0].startswith("time: about 16 min 40 s with setup (")
    saved = session.get_one(IngestRun, row_id)
    assert saved.status == "ok"
    assert saved.counts == {"seconds": 1000, "slowest": "crawl store", "slowest_seconds": 370, "warned": True}


def test_a_row_that_cannot_be_written_is_said_in_the_summary(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: Session) -> int:
        raise RuntimeError("private value")

    monkeypatch.setattr(run_times, "start", broken)
    clock = clock_at(500, None)
    run_job.start_clock(session, clock)
    lines = run_job.finish_clock(session, clock)
    assert lines[1:] == [run_job.TIMES_FAILED]
    assert "private" not in "".join(lines)


def test_every_step_name_has_plain_words() -> None:
    import inspect
    import re

    from jobagent.pipeline import crawl

    source = inspect.getsource(run_job) + inspect.getsource(crawl)
    names = set(re.findall(r'timer\.(?:step|add)\(\s*"([^"]+)"', source))
    assert len(names) == 13
    assert names == set(run_times.PLAIN)


def test_the_log_address_is_a_link_in_the_email() -> None:
    warning = f"The run on 26 Dec, 07:00 did not finish. Find it in the run list: {run_times.LOG_URL}"
    digest = Digest([], "1 new", NOW.date(), (warning, "a <b> & c"))
    html = render_digest(digest)
    assert f'<a href="{run_times.LOG_URL}"' in html
    assert "a &lt;b&gt; &amp; c" in html  # still escaped
    assert f"Warning: {warning}" in render_text(digest)
