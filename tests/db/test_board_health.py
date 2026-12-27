"""The broken-board warning and the closing of missing jobs, over several runs, with a fake Gmail."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from jobagent.core.http import BlockedError, PoliteClient
from jobagent.core.settings import Settings
from jobagent.db import board_health, repo
from jobagent.db.board_health import Crawled
from jobagent.db.models import Job, Source
from jobagent.jobs import run as run_module
from jobagent.jobs.run import digest_step, health_step, stale_step
from jobagent.pipeline.crawl import CrawlResult
from jobagent.pipeline.dedupe import MergeReport
from tests.db.conftest import needs_db
from tests.db.test_crawl import SPECS, Builder, company, jobs_for, run, stored
from tests.db.test_digest_send import PROFILE
from tests.db.test_digest_send import settings as settings
from tests.db.test_digest_store import rank
from tests.fakes import FakeSource
from tests.mail_fakes import FakeMailer

pytestmark = needs_db

NOW = datetime(2026, 12, 24, 1, 20, tzinfo=UTC)
HALF_DAY = timedelta(hours=12)
CLOCK = [NOW]


@pytest.fixture
async def http() -> AsyncIterator[PoliteClient]:
    async with PoliteClient(min_delay=0) as client:
        yield client


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The time health_step sees; Boards.crawl moves it on by half a day."""
    monkeypatch.setattr(run_module, "now_utc", lambda: CLOCK[0])


class Boards:
    """Registry boards whose answer a test changes between runs; every crawl is a full sending run."""

    def __init__(self, session: Session, http: PoliteClient, *slugs: str) -> None:
        self.session, self.http = session, http
        self.companies = [company(s) for s in slugs]
        self.sources = {s: FakeSource(jobs_for(s, "1", "2")) for s in slugs}
        CLOCK[0] = NOW

    def breaks(self, slug: str) -> None:
        self.sources[slug] = FakeSource([], fail_after=0, error=BlockedError("403", host="x", status=403))

    def lists(self, slug: str, *ids: str) -> None:
        self.sources[slug] = FakeSource(jobs_for(slug, *ids))

    async def crawl(self, *, judge: bool = True) -> int:
        result = await run(self.session, self.companies, Builder(dict(self.sources)), self.http)
        if judge:
            assert health_step(self.session, result).endswith(" boards not working")
            CLOCK[0] += HALF_DAY
        return result.run_id

    def text(self) -> str | None:
        found = board_health.warning(self.session)
        return found.text if found else None


async def test_two_bad_runs_in_a_row_warn_and_one_does_not(session: Session, http: PoliteClient) -> None:
    boards = Boards(session, http, "acme", "good")
    await boards.crawl()
    boards.breaks("acme")
    await boards.crawl()
    assert boards.text() is None
    await boards.crawl()
    assert boards.text() == (
        "This job board may have stopped working, so new jobs there may be missing: Acme (could not be read, "
        "since 24 Dec). Check it in companies.yaml."
    )


async def test_a_good_run_between_starts_the_count_again(session: Session, http: PoliteClient) -> None:
    boards = Boards(session, http, "acme")
    for broken in (False, True, False, True):
        boards.breaks("acme") if broken else boards.lists("acme", "1")
        await boards.crawl()
    assert boards.text() is None


async def test_an_emptied_board_counts_but_one_that_never_had_jobs_does_not(
    session: Session, http: PoliteClient
) -> None:
    boards = Boards(session, http, "acme", "newco")
    boards.lists("newco")
    await boards.crawl()
    boards.lists("acme")
    for _ in range(3):
        await boards.crawl()
    text = boards.text()
    assert text is not None
    assert "Acme (lists no jobs, since 24 Dec)" in text
    assert "Newco" not in text


async def test_an_incremental_source_with_nothing_new_is_fine(session: Session, http: PoliteClient) -> None:
    sources = repo.sync_registry(session, [company("shop", platform="amazon")])
    [source_id] = sources.values()
    for _ in range(3):
        assert board_health.record(session, {("shop", "amazon:shop"): Crawled(0, 0)}, NOW) == 0
    assert session.get_one(Source, source_id).crawl_state == {}


async def test_partial_runs_are_not_judged(session: Session, http: PoliteClient) -> None:
    boards = Boards(session, http, "acme")
    boards.breaks("acme")
    await boards.crawl()
    for _ in range(3):
        await boards.crawl(judge=False)  # --dry-run, --company
    assert boards.text() is None


async def test_a_board_no_longer_crawled_is_forgotten_and_other_state_kept(
    session: Session, http: PoliteClient
) -> None:
    boards = Boards(session, http, "acme", "good")
    boards.breaks("acme")
    await boards.crawl()
    source = session.execute(select(Source).where(Source.tenant == "acme")).scalar_one()
    repo.save_backfilled(session, source.id, ["q"])
    await boards.crawl()
    assert boards.text() is not None
    board_health.record(session, {("good", "greenhouse:good"): Crawled(2, 0)}, NOW)
    assert boards.text() is None
    assert source.crawl_state == {"backfilled": ["q"]}


async def test_many_boards_are_one_line(session: Session, http: PoliteClient) -> None:
    slugs = [f"co{i:02}" for i in range(12)]
    boards = Boards(session, http, *slugs)
    for slug in slugs:
        boards.breaks(slug)
    await boards.crawl()
    await boards.crawl()
    text = boards.text()
    assert text is not None
    assert text.startswith("These job boards may have")
    assert text.count("since") == board_health.NAMES_SHOWN
    assert " and 2 more. Check them" in text


# --- in the email: once per outage ------------------------------------------------------------------


def mail(session: Session, settings: Settings, mailer: FakeMailer, run_id: int) -> str:
    """The body of the email this run sent ("" when none)."""
    before = len(mailer.sent)
    digest_step(
        session, PROFILE, run_id=run_id, settings=settings, dry_run=False, mailer_factory=lambda _: mailer
    )
    if len(mailer.sent) == before:
        return ""
    part = mailer.sent[-1].get_body(("plain",))
    assert part is not None
    return part.get_content()


async def send_with_job(boards: Boards, settings: Settings, mailer: FakeMailer, job_id: str) -> str:
    """One run that finds a new job on the working board, and its email."""
    boards.lists("good", job_id)
    run_id = await boards.crawl()
    rank(boards.session, stored(boards.session, "good")[job_id].id, 85, "High")
    boards.session.commit()  # as the ranking step does
    return mail(boards.session, settings, mailer, run_id)


SAYS = "stopped working"


async def test_the_email_says_it_once_and_again_after_a_new_outage(
    session: Session, http: PoliteClient, settings: Settings
) -> None:
    boards, mailer = Boards(session, http, "acme", "good"), FakeMailer()
    await boards.crawl()
    boards.breaks("acme")
    assert SAYS not in await send_with_job(boards, settings, mailer, "a")
    assert SAYS in await send_with_job(boards, settings, mailer, "b")
    assert SAYS not in await send_with_job(boards, settings, mailer, "c")
    boards.lists("acme", "1")
    assert SAYS not in await send_with_job(boards, settings, mailer, "d")
    boards.breaks("acme")
    assert SAYS not in await send_with_job(boards, settings, mailer, "e")
    assert SAYS in await send_with_job(boards, settings, mailer, "f")


async def test_a_failed_send_says_it_again_and_alone_it_sends_nothing(
    session: Session, http: PoliteClient, settings: Settings
) -> None:
    boards, mailer = Boards(session, http, "acme", "good"), FakeMailer()
    await boards.crawl()
    boards.breaks("acme")
    await boards.crawl()
    assert mail(session, settings, mailer, await boards.crawl()) == ""  # due, but no new job
    mailer.fail_sends = 1
    assert await send_with_job(boards, settings, mailer, "a") == ""
    assert SAYS in mail(session, settings, mailer, await boards.crawl())


async def test_a_bug_in_the_check_costs_neither_the_run_nor_the_email(
    session: Session, http: PoliteClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("private text")

    boards, mailer = Boards(session, http, "good"), FakeMailer()
    monkeypatch.setattr(board_health, "warning", broken)
    assert "85 High" in await send_with_job(boards, settings, mailer, "a")
    monkeypatch.setattr(board_health, "record", broken)
    result = await run(session, boards.companies, Builder(dict(boards.sources)), http)
    assert health_step(session, result) == "board check: failed (RuntimeError)"


# --- closing missing jobs -----------------------------------------------------------------------


async def test_only_full_crawls_that_worked_count_as_missed(session: Session, http: PoliteClient) -> None:
    boards = Boards(session, http, "acme")
    await boards.crawl()
    for answer in ("missing", "error", "missing", "empty", "error", "empty"):
        if answer == "error":
            boards.breaks("acme")
        else:
            boards.lists("acme", *(["1"] if answer == "missing" else []))
        await boards.crawl()
        assert stale_step(session) == 0
    assert stored(session, "acme")["2"].missed_runs == 2
    boards.lists("acme", "1")
    await boards.crawl()
    assert stale_step(session) == 1
    session.expire_all()
    assert {k: j.status for k, j in stored(session, "acme").items()} == {"1": repo.ACTIVE, "2": repo.STALE}


async def test_a_closed_job_is_not_emailed(session: Session, http: PoliteClient, settings: Settings) -> None:
    boards, mailer = Boards(session, http, "acme"), FakeMailer()
    await boards.crawl()
    for job in stored(session, "acme").values():
        rank(session, job.id, 85, "High")
    session.execute(update(Job).where(Job.source_job_id == "2").values(missed_runs=3))
    boards.lists("acme", "1")
    run_id = await boards.crawl()
    assert stale_step(session) == 1
    assert mail(session, settings, mailer, run_id).count("85 High") == 1


def test_a_failure_to_close_jobs_is_a_note(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> int:
        raise RuntimeError("private text")

    monkeypatch.setattr(run_module.repo, "mark_stale", broken)
    assert stale_step(session) == "RuntimeError"


async def test_a_run_closes_jobs_before_and_after_the_yc_merge(
    session: Session, http: PoliteClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through _run: without ranking settings it stops after the filter."""
    boards = Boards(session, http, "acme")
    await boards.crawl()
    session.execute(update(Job).where(Job.source_job_id == "2").values(missed_runs=2))
    boards.lists("acme", "1")
    order: list[str] = []
    close, merge = run_module.stale_step, run_module.merge_yc_duplicates

    async def crawl_boards(session: Session, *_: object, **__: object) -> CrawlResult:
        return await run(session, boards.companies, Builder(dict(boards.sources)), http)

    def closing(session: Session) -> int | str:
        order.append("close")
        return close(session)

    def merging(session: Session, run_id: int) -> MergeReport:
        order.append("merge")
        return merge(session, run_id)

    monkeypatch.setattr(run_module, "crawl", crawl_boards)
    monkeypatch.setattr(run_module, "stale_step", closing)
    monkeypatch.setattr(run_module, "merge_yc_duplicates", merging)
    output = await run_module._run(session, boards.companies, SPECS, Settings(_env_file=None))  # pyright: ignore[reportCallIssue]
    assert order == ["close", "merge", "close"]
    assert output.stale_note == "closed jobs: 1 missing from 3 full crawls in a row"
    session.expire_all()
    assert stored(session, "acme")["2"].status == repo.STALE
