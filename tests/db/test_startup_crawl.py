"""The startup board crawl against the test database (skipped unless TEST_DATABASE_URL is set):
which boards, rotation, stale after 3, blocked, the Revion board end to end, a known companies.yaml
job unchanged by the new fields, a dry run before migration 0012, and the rank order."""

import copy
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import HttpUrl
from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.core.http import PoliteClient
from jobagent.core.llm import LlmLedger
from jobagent.db import board_checks, repo
from jobagent.db import startup_boards as board_store
from jobagent.db.models import BoardCheck, Company, DeadLetter, Job, Source
from jobagent.digest.select import STARTUP_OUTREACH, select_digest
from jobagent.jobs.startups import format_preview
from jobagent.pipeline import crawl as crawl_module
from jobagent.pipeline import startup_boards as sb
from jobagent.pipeline.crawl import CrawlResult, StartupCrawl, crawl, preview_startup_boards
from jobagent.pipeline.normalize import normalize
from jobagent.pipeline.rank import (
    MAX_OUTPUT_TOKENS,
    RULE_MODEL,
    build_messages,
    prompt_tokens,
    rank_survivors,
)
from tests.adapters.conftest import load_fixture
from tests.db.conftest import needs_db
from tests.db.test_rank_store import PROFILE, answer, sync
from tests.llm_fakes import FakeOpenAI, WordTokenizer

pytestmark = needs_db

NOW = datetime(2026, 12, 14, 1, 17, tzinfo=UTC)
HASH = "e" * 64
SPECS = dict.fromkeys(core.Tier, core.SearchSpec(keywords=[], countries=[]))
ASHBY = "https://api.ashbyhq.com/posting-api/job-board/{}"
LEVER = "https://api.lever.co/v0/postings/{}"
GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/{}/jobs"
RETRY_DAYS = 30


def startup(session: Session, slug: str, platform: str = "ashby", tenant: str | None = None) -> int:
    """A YC startup with a found board; returns the board's source id."""
    repo.upsert_yc_company(
        session, registry_slugs=frozenset(), slug=slug, name=slug.title(), website=f"https://{slug}.example"
    )
    company_id = session.scalars(select(Company.id).where(Company.slug == slug)).one()
    board_checks.save_source(session, company_id, core.Platform(platform), tenant or slug)
    board_checks.record(
        session,
        company_id,
        board_checks.FOUND,
        now=NOW,
        retry_days=RETRY_DAYS,
        platform=core.Platform(platform),
    )
    return session.scalars(
        select(Source.id).where(Source.company_id == company_id, Source.tenant == (tenant or slug))
    ).one()


def ashby_job(
    job_id: str, title: str = "Founding Engineer", location: str = "New York City"
) -> dict[str, Any]:
    item = copy.deepcopy(load_fixture("ashby_revion.json")["jobs"][0])
    return item | {"id": job_id, "title": title, "location": location}


def mock_ashby(mock: respx.MockRouter, tenant: str, response: httpx.Response) -> respx.Route:
    return mock.get(ASHBY.format(tenant), params={"includeCompensation": "true"}).mock(return_value=response)


def board_json(*jobs: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"apiVersion": "1", "jobs": list(jobs)})


async def run(
    session: Session,
    mock: respx.MockRouter,
    *,
    limit: int = sb.MAX_BOARDS_PER_RUN,
    now: datetime = NOW,
    companies: list[core.Company] | None = None,
) -> CrawlResult:
    found, bad = board_store.boards(session, frozenset())
    report = sb.StartupReport(total=len(found), bad_slugs=bad)
    startups = StartupCrawl(sb.take(found, limit), report, now=now, retry_days=RETRY_DAYS)
    async with PoliteClient(min_delay=0, max_attempts=1) as http:
        return await crawl(session, companies or [], SPECS, http=http, startups=startups)


def source_row(session: Session, source_id: int) -> Source:
    session.expire_all()
    return session.get_one(Source, source_id)


# --- which boards, in what order --------------------------------------------------------------------


def test_boards_are_active_startup_boards_oldest_crawled_first(session: Session) -> None:
    a = startup(session, "alpha")
    b = startup(session, "beta", "lever")
    c = startup(session, "gamma", "greenhouse")
    two = startup(session, "delta", "ashby", "delta")
    two_b = startup(session, "delta", "lever", "delta-eu")
    stale = startup(session, "stale-co")
    session.execute(update(Source).where(Source.id == stale).values(status=board_checks.SOURCE_STALE))
    startup(session, "mine")  # in companies.yaml: its sources are mine
    session.execute(update(Source).where(Source.id == a).values(last_crawled_at=NOW))
    session.execute(update(Source).where(Source.id == b).values(last_crawled_at=NOW - timedelta(hours=12)))

    found, bad = board_store.boards(session, frozenset({"mine"}))
    assert bad == 0
    assert [x.source_id for x in found] == [c, two, two_b, b, a]  # never crawled (by id), then oldest
    delta = [x for x in found if x.company.slug == "delta"]
    assert delta[0].company is delta[1].company
    assert [s.tenant for s in delta[0].company.sources] == ["delta", "delta-eu"]
    assert {x.company.tier for x in found} == {core.Tier.T1_STARTUP}

    plain, _ = board_store.boards(session, frozenset({"mine"}), with_state=False)
    assert [x.source_id for x in plain] == [a, b, c, two, two_b]  # source id order


# --- Revion end to end ------------------------------------------------------------------------------


async def test_revion_board_is_crawled_keeps_its_fields_and_reaches_the_startup_section(
    session: Session,
) -> None:
    source_id = startup(session, "revion")
    with respx.mock(assert_all_called=True) as mock:
        mock_ashby(mock, "revion", httpx.Response(200, json=load_fixture("ashby_revion.json")))
        result = await run(session, mock)

    assert result.outcomes == []  # the registry table stays the registry's
    assert [o.source for o in result.startup_outcomes] == ["ashby:revion"]
    assert result.startup is not None
    assert result.startup.summary() == "startup boards: crawled 1 of 1 (ok 1 (0 empty)); 1 jobs; 0 waiting"
    assert [(c.job.title, c.is_new) for c in result.jobs] == [("Founding Engineer", True)]

    job = session.scalars(select(Job).where(Job.source_id == source_id)).one()
    assert (job.location_raw, job.country, job.city) == ("New York City", "US", "New York")
    assert job.workplace_type == "onsite"
    assert job.pay_text == f"$150K {chr(0x2013)} $275K {chr(0x2022)} Offers Equity"
    row = source_row(session, source_id)
    assert (row.last_crawled_at, row.failed_runs, row.status) == (NOW, 0, "active")

    repo.upsert_rankings(
        session,
        [
            {
                "job_id": job.id,
                "profile_version": 1,
                "effective_profile_hash": HASH,
                "model": "gpt-5.4-mini",
                "score": 95,
                "fit": "High",
                "reason": "Same stack.",
            }
        ],
    )
    digest = select_digest(session, HASH, date(2026, 12, 14))
    assert digest is not None
    assert [s.name for s in digest.sections] == [STARTUP_OUTREACH]  # New York: outreach only
    [line] = digest.sections[0].lines
    assert (line.job_ids, line.tag) == ((job.id,), None)
    assert line.visa == job.visa_label == "Unknown"  # the posting says nothing about visas


# --- rotation -------------------------------------------------------------------------------------------


async def test_cap_and_rotation(session: Session) -> None:
    ids = [startup(session, slug) for slug in ("a-co", "b-co", "c-co")]
    with respx.mock(assert_all_called=False) as mock:
        for slug in ("a-co", "b-co", "c-co"):
            mock_ashby(mock, slug, board_json())
        first = await run(session, mock, limit=2)
        assert first.startup is not None
        assert (first.startup.crawled, first.startup.waiting) == (2, 1)
        found, _ = board_store.boards(session, frozenset())
        assert [b.source_id for b in found] == [ids[2], ids[0], ids[1]]  # the one left out goes first
        second = await run(session, mock, limit=2, now=NOW + timedelta(hours=12))
    assert second.startup is not None
    assert [o.company_slug for o in second.startup_outcomes] == ["c-co", "a-co"]
    assert second.startup.empty == 2


# --- failures: stale after 3, reset, other company, transient, blocked --------------------------------


async def test_gone_three_runs_in_a_row_goes_stale_and_back_to_detection(session: Session) -> None:
    source_id = startup(session, "gone-co")
    with respx.mock(assert_all_called=False) as mock:
        route = mock_ashby(mock, "gone-co", board_json(ashby_job("j1")))
        await run(session, mock)  # one job stored
        route.mock(return_value=httpx.Response(404, text="Not Found"))
        await run(session, mock)
        await run(session, mock)
        assert source_row(session, source_id).failed_runs == 2
        route.mock(return_value=board_json(ashby_job("j1")))
        await run(session, mock)  # a good run resets the count
        assert source_row(session, source_id).failed_runs == 0
        route.mock(return_value=httpx.Response(404, text="Not Found"))
        for _ in range(2):
            await run(session, mock)
        last = await run(session, mock)

    assert last.startup is not None
    assert last.startup.went_stale == 1
    row = source_row(session, source_id)
    assert (row.status, row.failed_runs) == ("stale", 3)
    assert session.scalars(select(Job.status).where(Job.source_id == source_id)).all() == ["stale"]
    check = session.scalars(select(BoardCheck).where(BoardCheck.company_id == row.company_id)).one()
    assert check.outcome == board_checks.STALE
    assert check.retry_after == NOW + timedelta(days=RETRY_DAYS)
    assert board_store.boards(session, frozenset())[0] == []  # no longer crawled
    errors = session.scalars(select(DeadLetter.error).where(DeadLetter.source_id == source_id)).all()
    assert len(errors) == 5
    assert all("FetchError" in e and "404" in e for e in errors)

    later = NOW + timedelta(days=RETRY_DAYS + 1)
    assert [c.slug for c in board_checks.candidates(session, later, frozenset())] == ["gone-co"]
    board_checks.save_source(session, row.company_id, core.Platform.ASHBY, "gone-co")  # found again
    row = source_row(session, source_id)
    assert (row.status, row.failed_runs) == ("active", 0)


async def test_greenhouse_board_of_another_company_is_a_failure(session: Session) -> None:
    source_id = startup(session, "acme", "greenhouse")
    other = {
        "id": 1,
        "title": "Backend Engineer",
        "company_name": "Globex",
        "location": {"name": "Bengaluru"},
        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
        "first_published": "2026-12-01T00:00:00Z",
        "content": "",
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(GREENHOUSE.format("acme"), params={"content": "true"}).mock(
            return_value=httpx.Response(200, json={"jobs": [other], "meta": {"total": 1}})
        )
        result = await run(session, mock)
    assert result.startup is not None
    assert result.startup.kinds[sb.MISMATCH] == 1
    assert session.scalars(select(Job).where(Job.source_id == source_id)).all() == []
    assert source_row(session, source_id).failed_runs == 1


async def test_transient_errors_leave_the_count_alone(session: Session) -> None:
    source_id = startup(session, "flaky", "lever")
    session.execute(update(Source).where(Source.id == source_id).values(failed_runs=2))
    with respx.mock(assert_all_called=True) as mock:
        mock.get(LEVER.format("flaky"), params={"mode": "json"}).mock(return_value=httpx.Response(503))
        result = await run(session, mock)
    assert result.startup is not None
    assert result.startup.kinds[sb.TRANSIENT] == 1
    row = source_row(session, source_id)
    assert (row.failed_runs, row.status, row.last_crawled_at) == (2, "active", NOW)


async def test_a_403_blocks_the_board_and_stops_every_other_ashby_board(session: Session) -> None:
    blocked = startup(session, "walled")
    after = startup(session, "next-co")
    lever = startup(session, "lev", "lever")
    with respx.mock(assert_all_called=False) as mock:
        mock_ashby(mock, "walled", board_json(ashby_job("w1")))
        await run(session, mock)  # one job stored, all three crawled once
        mock_ashby(mock, "walled", httpx.Response(403))
        untouched = mock_ashby(mock, "next-co", board_json())
        mock.get(LEVER.format("lev"), params={"mode": "json"}).mock(return_value=httpx.Response(200, json=[]))
        session.execute(
            update(Source).where(Source.id == after).values(last_crawled_at=NOW + timedelta(hours=1))
        )
        untouched.calls.reset()
        result = await run(session, mock, now=NOW + timedelta(hours=12))

    assert result.startup is not None
    assert result.startup.kinds[sb.BLOCKED] == 1
    assert result.startup.kinds[sb.HOST_STOPPED] == 1
    assert untouched.call_count == 0  # no request to the blocked host
    row = source_row(session, blocked)
    assert row.status == "blocked"
    assert row.blocked_reason is not None
    assert "BlockedError" in row.blocked_reason
    assert session.scalars(select(Job.status).where(Job.source_id == blocked)).all() == ["stale"]
    check = session.scalars(select(BoardCheck).where(BoardCheck.company_id == row.company_id)).one()
    assert (check.outcome, check.retry_after) == (board_checks.BLOCKED, None)
    assert source_row(session, after).last_crawled_at == NOW + timedelta(hours=1)  # not crawled
    assert source_row(session, lever).last_crawled_at == NOW + timedelta(hours=12)  # other host went on


# --- a known companies.yaml job is not changed by secondary locations ----------------------------------


def openai() -> core.Company:
    return core.Company(
        slug="openai",
        name="OpenAI",
        tier=core.Tier.T1,
        india_presence=True,
        europe_presence=True,
        us_transfer_path=True,
        sources=[core.SourceConfig(platform=core.Platform.ASHBY, tenant="openai")],
    )


async def test_known_openai_job_is_not_recreated_or_re_emailed(session: Session) -> None:
    board = load_fixture("ashby_openai.json")
    before = copy.deepcopy(board)
    for item in before["jobs"]:
        item.pop("secondaryLocations", None)  # as the adapter read it before Brick 24
    with respx.mock(assert_all_called=True) as mock:
        route = mock_ashby(mock, "openai", httpx.Response(200, json=before))
        async with PoliteClient(min_delay=0) as http:
            first = await crawl(session, [openai()], SPECS, http=http)
            rows = {j.source_job_id: (j.id, j.location_raw, j.country) for j in session.scalars(select(Job))}
            repo.upsert_rankings(
                session,
                [
                    {
                        "job_id": job_id,
                        "profile_version": 1,
                        "effective_profile_hash": HASH,
                        "model": "gpt-5.4-mini",
                        "score": 90,
                        "fit": "High",
                        "reason": "Same stack.",
                    }
                    for job_id, _, _ in rows.values()
                ],
            )
            emailed = repo.start_run(session)
            repo.begin_digest(session, emailed, [job_id for job_id, _, _ in rows.values()], "<x@y>")
            repo.mark_digest_sent(session, emailed, "gmail-1")
            route.mock(return_value=httpx.Response(200, json=board))  # now with secondaryLocations
            second = await crawl(session, [openai()], SPECS, http=http)

    assert first.new_job_ids
    assert second.new_job_ids == frozenset()  # nothing re-created
    session.expire_all()
    after = {j.source_job_id: j for j in session.scalars(select(Job))}
    assert {
        k: (j.id, j.location_raw, j.country) for k, j in after.items()
    } == rows  # identity, location, country
    with_secondary = [i for i in board["jobs"] if i.get("secondaryLocations") and i["id"] in after]
    assert with_secondary
    assert all(after[i["id"]].secondary_locations for i in with_secondary)
    assert select_digest(session, HASH, date(2026, 12, 14)) is None  # nothing goes out again


# --- dry run before migration 0012 ---------------------------------------------------------------------


async def test_dry_run_works_without_migration_0012(session: Session) -> None:
    startup(session, "revion")
    for table, column in (
        ("source", "last_crawled_at"),
        ("source", "failed_runs"),
        ("job", "workplace_type"),
        ("job", "pay_text"),
        ("job", "secondary_locations"),
    ):
        session.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))  # rolled back with the test
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(session.connection(), "before_cursor_execute", record)
    found, _ = board_store.boards(session, frozenset(), with_state=False)
    with respx.mock(assert_all_called=True) as mock:
        mock_ashby(mock, "revion", httpx.Response(200, json=load_fixture("ashby_revion.json")))
        async with PoliteClient(min_delay=0) as http:
            fetched = await preview_startup_boards(found, SPECS[core.Tier.T1_STARTUP], http)
    assert statements
    names = ("last_crawled_at", "failed_runs", "workplace_type", "pay_text", "secondary_locations")
    assert not [s for s in statements if any(n in s for n in names)]
    out = format_preview(fetched, len(found))
    assert "  revion  ashby  1 jobs" in out
    assert out.endswith("startup boards (dry run): fetched 1 of 1 (ok 1); 1 jobs")


# --- rank order -----------------------------------------------------------------------------------------


def startup_company(slug: str) -> core.Company:
    return core.Company(
        slug=slug,
        name=slug.title(),
        tier=core.Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[core.SourceConfig(platform=core.Platform.ASHBY, tenant=slug)],
    )


def rank_job(slug: str, location: str) -> core.NormalizedJob:
    raw = core.RawJob(
        source_job_id=f"{slug}-1",
        company_slug=slug,
        title="Founding Engineer",
        location_raw=location,
        url=HttpUrl(f"https://jobs.example/{slug}/1"),
        posted_at=NOW,
        raw={},
        has_description=True,
        description_text=f"Python and Kafka at {slug}.",
    )
    return normalize(raw, source=f"ashby:{slug}")


async def test_rank_order_tier1_then_can_apply_then_other_startup_jobs(session: Session) -> None:
    big = openai()
    us, india = startup_company("usco"), startup_company("indco")
    companies = {c.slug: c for c in (big, us, india)}
    jobs = [
        rank_job("usco", "New York City"),
        rank_job("indco", "Bengaluru, India"),
        rank_job("openai", "London, UK"),
    ]
    sources = repo.sync_registry(session, list(companies.values()))
    run_id = repo.start_run(session)
    for job in jobs:
        repo.upsert_jobs(
            session,
            run_id=run_id,
            source_id=sources[(job.company_slug, "ashby", job.company_slug)],
            jobs=[job],
            complete=False,
        )

    async def rank(budget: int) -> tuple[FakeOpenAI, list[tuple[str, str]]]:
        fake = FakeOpenAI(answer(), answer(), answer())
        result = await rank_survivors(
            session,
            jobs,
            companies,
            sources={},
            client=fake.client,
            profile=sync(effective_hash=str(budget).rjust(64, "0")),
            model="gpt-5.4-nano",
            tokenizer=WordTokenizer(),
            token_budget=budget,
            ledger=LlmLedger(),
            run_id=run_id,
            concurrency=1,
        )
        return fake, [(r.job.company_slug, r.model) for r in result.ranked]

    fake, ranked = await rank(10_000_000)
    called = [str(r["messages"][-1]["content"]) for r in fake.requests]
    assert [next(s for s in ("openai", "indco", "usco") if s in c) for c in called] == [
        "openai",
        "indco",
        "usco",
    ]
    assert [slug for slug, _ in ranked] == ["openai", "indco", "usco"]

    messages, _ = build_messages(PROFILE, jobs[2], big, WordTokenizer())
    one = prompt_tokens(WordTokenizer(), messages) + MAX_OUTPUT_TOKENS
    spent = 1200  # each fake answer reports 1,000 prompt + 200 completion tokens
    _, ranked = await rank(2 * spent + one - 1)  # room for two calls: the US startup job, first in, waits
    assert ranked == [("openai", "gpt-5.4-nano"), ("indco", "gpt-5.4-nano"), ("usco", RULE_MODEL)]


# --- logs: counts and ids only ------------------------------------------------------------------------


async def test_logs_and_notes_carry_counts_and_ids_only(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    startup(session, "revion")
    startup(session, "gone-co")
    caplog.set_level(logging.DEBUG, logger="jobagent")
    with respx.mock(assert_all_called=True) as mock:
        mock_ashby(mock, "revion", httpx.Response(200, json=load_fixture("ashby_revion.json")))
        mock_ashby(mock, "gone-co", httpx.Response(404, text="Not Found"))
        result = await run(session, mock)
        found, _ = board_store.boards(session, frozenset(), with_state=False)
        async with PoliteClient(min_delay=0, max_attempts=1) as http:
            preview = format_preview(
                await preview_startup_boards(found, SPECS[core.Tier.T1_STARTUP], http), 2
            )
    assert result.startup is not None
    printed = "\n".join([caplog.text, result.startup.summary(), preview])
    for private in ("Founding Engineer", "$150K", "jobs.ashbyhq.com/revion/", "New York", "?"):
        assert private not in printed
    assert "gone-co  ashby  gone: FetchError" in preview
    assert "ashby:" not in preview  # no board tokens


# --- stored in groups -------------------------------------------------------------------------------


async def crawl_boards(session: Session, count: int) -> tuple[CrawlResult, list[str]]:
    """`count` boards, two jobs each except the first (empty); the statements the whole crawl made."""
    for i in range(count):
        startup(session, f"co-{i}")
    session.commit()
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        with respx.mock() as mock:
            for i in range(count):
                jobs = [ashby_job(f"{i}-a"), ashby_job(f"{i}-b")] if i else []
                mock_ashby(mock, f"co-{i}", board_json(*jobs))
            return await run(session, mock), statements
    finally:
        event.remove(connection, "before_cursor_execute", record)


async def test_a_crawl_of_50_boards_takes_a_few_statements(session: Session) -> None:
    result, statements = await crawl_boards(session, 50)
    assert len(result.new_job_ids) == 98
    assert result.startup is not None
    assert (result.startup.crawled, result.startup.jobs, result.startup.empty) == (50, 98, 1)
    assert "one by one" not in result.startup.summary()
    assert 0 < len(statements) <= 30  # one board at a time took about 13 each


async def test_a_failed_group_of_boards_is_counted_once(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any) -> Any:
        raise RuntimeError

    monkeypatch.setattr(crawl_module, "_store_together", fail)
    result, _ = await crawl_boards(session, 4)
    assert len(result.new_job_ids) == 6
    assert result.startup is not None
    assert (result.startup.crawled, result.startup.jobs, result.startup.empty) == (4, 6, 1)
    assert result.startup.summary().endswith("; 1 groups stored one by one")
