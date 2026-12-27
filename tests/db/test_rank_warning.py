"""AI ranking failures end to end: jobs held back, retried from the database, and one warning a day."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from jobagent.core import llm
from jobagent.core.settings import Settings
from jobagent.db import rank_warning, repo
from jobagent.db.models import Job
from jobagent.db.rank_warning import BUDGET, RankFailures
from jobagent.db.suggest import latest_effective_hash
from jobagent.digest.startups import _not_ranked, _ranked_low
from jobagent.jobs import run as run_module
from jobagent.jobs.run import digest_step, rank_failed_text
from jobagent.pipeline.profile import CvError, ProfileSync
from jobagent.pipeline.rank import hold_unranked
from tests.db.conftest import needs_db
from tests.db.test_crawl import SPECS, Builder, company, jobs_for
from tests.db.test_digest_send import PROFILE, add_jobs
from tests.db.test_digest_send import settings as settings
from tests.db.test_rank_store import MODEL, answer, job, rank, rankings, store, sync
from tests.fakes import FakeSource
from tests.llm_fakes import FakeOpenAI
from tests.mail_fakes import FakeMailer

pytestmark = needs_db

NOW = datetime(2026, 12, 24, 1, 20, tzinfo=UTC)
NO_CREDIT = "OpenAI credit is empty or its spending limit is reached"


def credit(*ids: int) -> RankFailures:
    return RankFailures(dict.fromkeys(ids, llm.NO_CREDIT))


class Runs:
    """Sending runs half a day apart."""

    def __init__(self, session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
        self.session, self.settings, self.mailer, self.now = session, settings, FakeMailer(), NOW
        monkeypatch.setattr(run_module, "now_utc", lambda: self.now)

    def send(self, failures: RankFailures, profile: ProfileSync | None = PROFILE) -> str:
        """The text of this run's email ("" when none was sent)."""
        before = len(self.mailer.sent)
        run_id = repo.start_run(self.session)
        self.session.commit()
        digest_step(
            self.session,
            profile,
            run_id=run_id,
            settings=self.settings,
            dry_run=False,
            failures=failures,
            mailer_factory=lambda _: self.mailer,
        )
        self.now += timedelta(hours=12)
        if len(self.mailer.sent) == before:
            return ""
        part = self.mailer.sent[-1].get_body(("plain",))
        assert part is not None
        return part.get_content()


@pytest.fixture
def runs(session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Runs:
    return Runs(session, settings, monkeypatch)


def test_the_warning_is_sent_without_jobs_and_once_a_day(runs: Runs) -> None:
    text = runs.send(credit(1, 2))
    assert text.startswith("AI ranking failed\n")
    assert f"Warning: AI ranking failed: {NO_CREDIT}, 2 jobs are waiting." in text
    assert runs.send(credit(1, 2, 3)) == ""  # the same day
    assert "3 jobs are waiting" in runs.send(credit(1, 2, 3))  # the next day
    assert runs.send(RankFailures()) == ""


def test_the_same_day_email_with_jobs_does_not_repeat_it(runs: Runs) -> None:
    runs.send(credit(1))
    add_jobs(runs.session, "7")
    text = runs.send(credit(1))
    assert "1 new" in text
    assert "AI ranking" not in text


def test_a_failed_send_says_it_again(runs: Runs) -> None:
    runs.mailer.fail_sends = 1
    assert runs.send(credit(1)) == ""
    assert "1 job is waiting" in runs.send(credit(1))


def test_a_failed_profile_step_still_reaches_me(runs: Runs) -> None:
    add_jobs(runs.session, "7")  # ranked before: it waits for a run with a profile
    failed = RankFailures(dict.fromkeys((91, 92, 93), "step"), rank_failed_text(CvError("private")))
    text = runs.send(failed, profile=None)
    assert "AI ranking failed: the CV could not be read, 3 jobs are waiting." in text
    assert "private" not in text
    assert runs.mailer.jobs_emailed() == []
    assert runs.send(failed, profile=None) == ""


def test_reasons(session: Session) -> None:
    def text(jobs: dict[int, str]) -> str | None:
        return rank_warning.warning(session, RankFailures(jobs), NOW.date())

    assert text({}) is None
    assert str(text({1: BUDGET, 2: BUDGET})).startswith("AI ranking is not finished: ")
    mixed = str(text({1: BUDGET, 2: BUDGET, 3: llm.UNREACHABLE}))
    assert mixed.startswith("AI ranking failed: OpenAI could not be reached, 3 jobs are waiting")
    assert NO_CREDIT in str(text({1: llm.UNREACHABLE, 2: llm.UNREACHABLE, 3: llm.NO_CREDIT}))


def test_a_job_already_emailed_is_not_waiting(session: Session) -> None:
    run_id = repo.start_run(session)
    repo.begin_digest(session, run_id, [1], "<m>")
    repo.mark_digest_sent(session, run_id, "g")
    assert rank_warning.warning(session, credit(1), NOW.date()) is None


# --- held back, then ranked --------------------------------------------------------------------------


async def test_a_waiting_job_is_ranked_later_even_when_its_board_is_not_read(session: Session) -> None:
    jobs = [job("1")]
    run_id = store(session, jobs)
    await rank(session, jobs, FakeOpenAI(), run_id, budget=10)
    ids = {r.job_id for r in rankings(session)}
    assert _not_ranked(session, sync().effective_hash) == ids

    fake = FakeOpenAI(answer(77))
    again = await rank(session, [], fake, run_id)  # this crawl brought nothing
    session.expire_all()
    assert (again.report.retried, again.report.llm) == (1, 1)
    assert "Python on Kafka" in str(fake.requests[0]["messages"][-1]["content"])
    assert [(r.model, r.score) for r in rankings(session)] == [(MODEL, 77)]
    assert (await rank(session, [], FakeOpenAI(), run_id)).report.candidates == 0


async def test_closed_and_emailed_jobs_are_not_tried_again(session: Session) -> None:
    jobs = [job("1"), job("2")]
    run_id = store(session, jobs)
    await rank(session, jobs, FakeOpenAI(), run_id, budget=10)
    first, second = sorted(r.job_id for r in rankings(session))
    session.execute(update(Job).where(Job.id == first).values(status=repo.STALE))
    repo.begin_digest(session, run_id, [second], "<m>")
    repo.mark_digest_sent(session, run_id, "g")
    assert (await rank(session, [], FakeOpenAI(), run_id)).report.candidates == 0


async def test_a_rough_low_score_does_not_count_as_ranked_low(session: Session) -> None:
    run_id = store(session, [job("1")])
    await rank(session, [job("1")], FakeOpenAI(), run_id, budget=10)
    for row in rankings(session):
        row.fit = "Low"
    session.flush()
    assert _ranked_low(session, sync().effective_hash) == frozenset()


async def test_a_waiting_job_survives_a_new_cv(session: Session) -> None:
    run_id = store(session, [job("1")])
    await rank(session, [job("1")], FakeOpenAI(), run_id, budget=10)
    new = sync(2, "f" * 64)
    assert (await rank(session, [], FakeOpenAI(answer(77)), run_id, profile=new)).report.llm == 1
    assert (await rank(session, [], FakeOpenAI(), run_id, profile=new)).report.candidates == 0


async def test_jobs_of_a_run_without_a_profile_are_kept(session: Session) -> None:
    run_id = store(session, [job("1"), job("2")])
    await rank(session, [job("1")], FakeOpenAI(answer(60)), run_id)
    assert len(hold_unranked(session, [job("1"), job("2")])) == 1  # the AI has ranked the other one
    assert latest_effective_hash(session) == sync().effective_hash
    fake = FakeOpenAI(answer(77))
    assert (await rank(session, [], fake, run_id)).report.llm == 1
    assert "Python on Kafka" in str(fake.requests[0]["messages"][-1]["content"])


def test_main_emails_the_warning_and_keeps_the_jobs_when_the_cv_fails(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real main and _run: one board, a CV that cannot be read, a fake Gmail."""
    for name in ("OPENAI_API_KEY", "RANK_MODEL", "PROFILE_MODEL", "CV_BLOB_SAS_URL"):
        monkeypatch.setenv(name, "https://example.com/x")
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/none")
    monkeypatch.setenv("COMMANDS_ENABLED", "false")
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)

    async def nothing(*_: object, **__: object) -> None: ...

    async def no_cv(*_: object, **__: object) -> None:
        raise CvError("private")

    crawl = run_module.crawl
    board = Builder({"acme": FakeSource(jobs_for("acme", "1", "2"))})
    monkeypatch.setattr(run_module, "crawl", lambda *a, **k: crawl(*a, **{**k, "build": board}))
    mailer = FakeMailer()
    step = run_module.digest_step
    monkeypatch.setattr(
        run_module, "digest_step", lambda *a, **k: step(*a, **k, mailer_factory=lambda _: mailer)
    )
    monkeypatch.setattr(run_module, "ensure_encoding_file", nothing)
    monkeypatch.setattr(run_module, "ensure_profile", no_cv)
    monkeypatch.setattr(run_module, "make_engine", MagicMock())
    opened = MagicMock()
    opened.return_value.__enter__.return_value = session
    monkeypatch.setattr(run_module, "Session", opened)
    monkeypatch.setattr(run_module, "load_registry", lambda _: [company("acme")])
    monkeypatch.setattr(run_module, "load_search_specs", lambda _: SPECS)
    for name in ("load_yc_directory", "load_board_detect"):
        monkeypatch.setattr(run_module, name, lambda _: None)
    monkeypatch.setattr(run_module, "_yc_jobs_plan", lambda *_: (None, None))

    assert run_module.main([]) == 1  # still a failed run for the health check
    [message] = mailer.sent
    part = message.get_body(("plain",))
    assert part is not None
    assert "AI ranking failed: the CV could not be read, 2 jobs are waiting." in part.get_content()
    assert len(rankings(session)) == 2
