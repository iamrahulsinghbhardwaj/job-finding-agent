"""Board detection against the test database: candidates, the daily cap, outcomes and saved boards."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.core.http import PoliteClient
from jobagent.db import board_checks, repo
from jobagent.db.models import BoardCheck, Company, Source
from jobagent.pipeline.board_detect import BoardRef
from tests.db.conftest import needs_db
from tests.pipeline.test_board_detect import ASHBY_API, ASHBY_JOBS, HOME, mock_site

pytestmark = needs_db

NOW = datetime(2026, 12, 13, 1, 17, tzinfo=UTC)
CONFIG = core.BoardDetectConfig(per_day=2, retry_days=30)


def startup(session: Session, slug: str, *, website: str | None = None, **fields: Any) -> int:
    repo.upsert_yc_company(
        session,
        registry_slugs=frozenset(),
        slug=slug,
        name=slug.title(),
        website=website if website is not None else f"https://{slug}.example",
        **fields,
    )
    return session.scalars(select(Company.id).where(Company.slug == slug)).one()


def slugs(session: Session, now: datetime = NOW, registry: frozenset[str] = frozenset()) -> list[str]:
    return sorted(c.slug for c in board_checks.candidates(session, now, registry))


def check(session: Session, company_id: int) -> BoardCheck:
    session.expire_all()
    return session.scalars(select(BoardCheck).where(BoardCheck.company_id == company_id)).one()


def sources(session: Session, company_id: int) -> list[tuple[str, str, str]]:
    rows = session.scalars(select(Source).where(Source.company_id == company_id)).all()
    return sorted((s.kind, s.platform, s.tenant) for s in rows)


# --- candidates and outcomes -------------------------------------------------------------------


def test_candidates_are_confirmed_startups_with_a_website_and_no_source(session: Session) -> None:
    startup(session, "fresh")
    startup(session, "nosite", website="")
    has_source = startup(session, "sourced")
    board_checks.save_source(session, has_source, core.Platform.LEVER, "sourced")
    repo.add_discovered_company(
        session, slug="vcco", name="Vcco", source_list="vc:a16z", suggested_tier=core.Tier.T1_STARTUP
    )  # unreviewed
    startup(session, "mine")
    assert slugs(session, registry=frozenset({"mine"})) == ["fresh"]


def test_retry_rules(session: Session) -> None:
    ids = {slug: startup(session, slug) for slug in ("found", "nf", "mm", "blocked", "failed")}
    for slug, outcome in (
        ("found", board_checks.FOUND),
        ("nf", board_checks.NOT_FOUND),
        ("mm", board_checks.MISMATCH),
        ("blocked", board_checks.BLOCKED),
        ("failed", board_checks.FAILED),
    ):
        board_checks.record(session, ids[slug], outcome, now=NOW, retry_days=30)
    assert slugs(session) == []
    assert slugs(session, NOW + timedelta(days=1)) == ["failed"]
    assert slugs(session, NOW + timedelta(days=30)) == ["failed", "mm", "nf"]  # never found or blocked
    assert check(session, ids["blocked"]).retry_after is None


def test_record_upserts_and_counts_attempts(session: Session) -> None:
    company_id = startup(session, "acme")
    board_checks.record(session, company_id, board_checks.FAILED, now=NOW, retry_days=30, error="x" * 999)
    later = NOW + timedelta(days=2)
    board_checks.record(
        session,
        company_id,
        board_checks.FOUND,
        now=later,
        retry_days=30,
        platform=core.Platform.ASHBY,
        tenant="acme",
    )
    row = check(session, company_id)
    assert (row.outcome, row.attempts, row.platform, row.tenant, row.error) == (
        "found",
        2,
        "ashby",
        "acme",
        None,
    )
    assert row.checked_at == later


def test_checked_today_counts_from_midnight_utc(session: Session) -> None:
    a, b = startup(session, "a"), startup(session, "b")
    board_checks.record(session, a, board_checks.NOT_FOUND, now=NOW - timedelta(hours=2), retry_days=30)
    board_checks.record(session, b, board_checks.NOT_FOUND, now=NOW, retry_days=30)
    assert board_checks.checked_today(session, NOW) == 1  # 23:17 UTC yesterday does not count


def test_saving_the_same_board_twice_keeps_one_source(session: Session) -> None:
    company_id = startup(session, "acme")
    board_checks.save_source(session, company_id, core.Platform.ASHBY, "acme")
    board_checks.save_source(session, company_id, core.Platform.ASHBY, "acme")
    assert sources(session, company_id) == [("platform", "ashby", "acme")]


# --- a detection run ---------------------------------------------------------------------------


async def detect_run(session: Session, *, apply: bool, limit: int | None = None) -> Any:
    from jobagent.pipeline.board_detect import run_detection

    async with PoliteClient(min_delay=0, max_attempts=1) as http:
        return await run_detection(
            session, http, config=CONFIG, registry_slugs=frozenset(), now=NOW, apply=apply, limit=limit
        )


def mock_sites(mock: respx.MockRouter) -> None:
    mock.get(url__startswith=f"{ASHBY_API}/acme").respond(200, json=ASHBY_JOBS)
    mock_site(
        mock, "https://acme.example", {"/": HOME, "/careers": '<a href="https://jobs.ashbyhq.com/acme">j</a>'}
    )
    mock_site(mock, "https://empty.example", {"/": HOME, "/careers": "<p>soon</p>"})
    mock_site(mock, "https://wall.example", {"/": 403})


async def test_apply_records_outcomes_and_saves_found_boards(session: Session) -> None:
    ids = {slug: startup(session, slug) for slug in ("acme", "empty", "wall")}
    with respx.mock(assert_all_called=False) as mock:
        mock_sites(mock)
        report = await detect_run(session, apply=True, limit=3)
    assert dict(report.outcomes) == {"found": 1, "not_found": 1, "blocked": 1}
    assert dict(report.boards) == {"ashby": 1}
    assert sources(session, ids["acme"]) == [("platform", "ashby", "acme")]
    assert sources(session, ids["empty"]) == []
    assert (check(session, ids["acme"]).outcome, check(session, ids["wall"]).outcome) == ("found", "blocked")
    assert check(session, ids["empty"]).retry_after == NOW + timedelta(days=30)


async def test_dry_run_writes_nothing(session: Session) -> None:
    ids = [startup(session, slug) for slug in ("acme", "empty")]
    with respx.mock(assert_all_called=False) as mock:
        mock_sites(mock)
        report = await detect_run(session, apply=False, limit=5)
    assert report.checked == 2
    assert dict(report.boards) == {"ashby": 1}
    assert all(sources(session, i) == [] for i in ids)
    assert session.scalars(select(BoardCheck)).all() == []


async def test_the_daily_cap_is_shared_by_both_runs(session: Session) -> None:
    for slug in ("acme", "empty", "wall"):
        startup(session, slug)
    with respx.mock(assert_all_called=False) as mock:
        mock_sites(mock)
        first = await detect_run(session, apply=True)  # per_day = 2
        second = await detect_run(session, apply=True)
    assert (first.checked, first.waiting) == (2, 1)
    assert (second.checked, second.waiting) == (0, 1)


# --- YC regions (Brick 22's upsert) ------------------------------------------------------------


def regions(session: Session, slug: str) -> list[str]:
    session.expire_all()
    return session.scalars(select(Company.regions).where(Company.slug == slug)).one()


def test_yc_upsert_stores_and_refreshes_regions(session: Session) -> None:
    startup(session, "acme", regions=["Remote", "India", "India"])
    assert regions(session, "acme") == ["India", "Remote"]
    startup(session, "acme", regions=["Europe"])
    assert regions(session, "acme") == ["Europe"]  # a YC row: refreshed
    startup(session, "acme", regions=[])
    assert regions(session, "acme") == ["Europe"]  # nothing new: kept


def test_yc_upsert_fills_regions_only_when_empty_on_other_rows(session: Session) -> None:
    repo.add_discovered_company(
        session, slug="vcco", name="Vcco", source_list="vc:a16z", suggested_tier=core.Tier.OTHER
    )
    startup(session, "vcco", regions=["India"])
    assert regions(session, "vcco") == ["India"]
    startup(session, "vcco", regions=["Europe"])
    assert regions(session, "vcco") == ["India"]


def hiring(session: Session, slug: str) -> bool | None:
    session.expire_all()
    return session.scalars(select(Company.is_hiring).where(Company.slug == slug)).one()


def test_yc_upsert_stores_and_refreshes_is_hiring(session: Session) -> None:
    startup(session, "acme", is_hiring=True)
    assert hiring(session, "acme") is True
    startup(session, "acme", is_hiring=False)
    assert hiring(session, "acme") is False  # a YC row: refreshed daily (stopped hiring)
    startup(session, "acme", is_hiring=True)
    assert hiring(session, "acme") is True  # started again
    startup(session, "acme")
    assert hiring(session, "acme") is True  # flag missing from the hit: kept
    startup(session, "new")
    assert hiring(session, "new") is None  # unknown


def test_yc_upsert_fills_is_hiring_only_when_empty_on_other_rows(session: Session) -> None:
    repo.add_discovered_company(
        session, slug="vcco", name="Vcco", source_list="vc:a16z", suggested_tier=core.Tier.OTHER
    )
    startup(session, "vcco", is_hiring=False)
    assert hiring(session, "vcco") is False
    startup(session, "vcco", is_hiring=True)
    assert hiring(session, "vcco") is False


def test_candidates_carry_is_hiring(session: Session) -> None:
    startup(session, "yes", is_hiring=True)
    startup(session, "no", is_hiring=False)
    startup(session, "unknown")
    found = {c.slug: c.is_hiring for c in board_checks.candidates(session, NOW, frozenset())}
    assert found == {"yes": True, "no": False, "unknown": None}


async def test_dry_run_never_reads_board_check_regions_or_is_hiring(session: Session) -> None:
    """A dry run works on a database before migration 0011 (no board_check, no company.regions or
    company.is_hiring)."""
    ids = {slug: startup(session, slug) for slug in ("acme", "empty")}
    session.execute(text("DROP TABLE board_check"))  # rolled back with the test's transaction
    session.execute(text("ALTER TABLE company DROP COLUMN regions"))
    session.execute(text("ALTER TABLE company DROP COLUMN is_hiring"))
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(session.connection(), "before_cursor_execute", record)
    with respx.mock(assert_all_called=False) as mock:
        mock_sites(mock)
        report = await detect_run(session, apply=False, limit=5)
    assert statements  # the candidates were read
    assert not [s for s in statements if any(w in s for w in ("board_check", "regions", "is_hiring"))]
    assert (report.checked, dict(report.outcomes)) == (2, {"found": 1, "not_found": 1})
    assert report.found == [("Acme", BoardRef(core.Platform.ASHBY, "acme"))]
    assert all(sources(session, i) == [] for i in ids.values())


# --- upcoming batches ----------------------------------------------------------------------------


def test_not_started_needs_its_batch_start_and_is_not_counted_in_the_cap(session: Session) -> None:
    company_id = startup(session, "soon")
    with pytest.raises(ValueError, match="not_started"):
        board_checks.record(session, company_id, board_checks.NOT_STARTED, now=NOW, retry_days=30)
    with pytest.raises(ValueError, match="not_started"):
        board_checks.record(session, company_id, board_checks.NOT_FOUND, now=NOW, retry_days=30, retry_at=NOW)
    start = datetime(2027, 1, 1, tzinfo=UTC)
    board_checks.record(session, company_id, board_checks.NOT_STARTED, now=NOW, retry_days=30, retry_at=start)
    assert board_checks.checked_today(session, NOW) == 0
    assert slugs(session) == []
    assert slugs(session, start) == ["soon"]  # due on the batch start


async def test_upcoming_batches_are_held_back_without_requests(session: Session) -> None:
    ids = {slug: startup(session, slug, yc_batch=batch) for slug, batch in (("acme", "F26"), ("soon", "W27"))}
    with respx.mock(assert_all_called=False) as mock:
        mock_sites(mock)
        soon_site = mock.get(url__startswith="https://soon.example").respond(200, text="<p>x</p>")
        report = await detect_run(session, apply=True, limit=5)
    assert (report.checked, report.not_started, report.waiting) == (1, 1, 0)
    assert soon_site.call_count == 0  # no requests to an upcoming company
    soon = check(session, ids["soon"])
    assert (soon.outcome, soon.retry_after) == ("not_started", datetime(2027, 1, 1, tzinfo=UTC))
    assert sources(session, ids["acme"]) == [("platform", "ashby", "acme")]
    assert board_checks.checked_today(session, NOW) == 1  # only the real check counts


async def test_dry_run_counts_upcoming_batches_and_writes_nothing(session: Session) -> None:
    startup(session, "soon", yc_batch="W27")
    with respx.mock(assert_all_called=False) as mock:
        soon_site = mock.get(url__startswith="https://soon.example").respond(200, text="<p>x</p>")
        report = await detect_run(session, apply=False, limit=5)
    assert (report.checked, report.not_started, soon_site.call_count) == (0, 1, 0)
    assert session.scalars(select(BoardCheck)).all() == []
