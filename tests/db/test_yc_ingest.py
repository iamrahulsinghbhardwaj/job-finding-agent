"""YC directory ingestion against the test database: tier protection, recorded runs, the stop rule."""

import argparse
import dataclasses
from datetime import UTC, datetime, time
from functools import partial
from typing import Any

import pytest
import respx
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.core.clock import now_utc
from jobagent.core.http import PoliteClient
from jobagent.db import ingest_runs, repo
from jobagent.db.models import Company, CompanySize, IngestRun
from jobagent.ingest.yc_directory import (
    NAME,
    ROBOTS_URL,
    IngestReport,
    YcCompany,
    apply_companies,
    ingest,
    ingest_if_due,
    preview_companies,
)
from jobagent.jobs import yc as yc_cli
from tests.db.conftest import needs_db
from tests.ingest.test_yc_directory import BY_BATCH, CONFIG, TODAY, index_responder, mock_site

pytestmark = needs_db

REGISTRY = frozenset({"stripe"})


def get(session: Session, slug: str) -> Company:
    session.expire_all()
    return session.scalars(select(Company).where(Company.slug == slug)).one()


def upsert(session: Session, slug: str, **fields: Any) -> str:
    details: dict[str, Any] = {"name": slug.title(), "yc_batch": "W24", "team_size": 40} | fields
    return repo.upsert_yc_company(session, registry_slugs=REGISTRY, slug=slug, **details)


def discovered(session: Session, slug: str, source: str, **fields: Any) -> None:
    repo.add_discovered_company(
        session, slug=slug, name="Old Name", source_list=source, suggested_tier=core.Tier.OTHER, **fields
    )


def company_count(session: Session) -> int:
    return session.execute(select(func.count()).select_from(Company)).scalar_one()


# --- tier protection ---------------------------------------------------------------------------


def test_new_company_is_a_confirmed_t1_startup(session: Session) -> None:
    assert upsert(session, "rocket", website="https://rocket.example", niche="Infrastructure") == repo.YC_NEW
    row = get(session, "rocket")
    assert (row.tier, row.review_status, row.source_list) == ("T1_STARTUP", "confirmed", "yc")
    assert (row.yc_batch, row.team_size, row.niche) == ("W24", 40, "Infrastructure")


def test_yc_rows_are_refreshed(session: Session) -> None:
    upsert(session, "rocket", team_size=40, one_liner="old")
    assert upsert(session, "rocket", name="Rocket Labs", team_size=55, one_liner="new") == repo.YC_REFRESHED
    row = get(session, "rocket")
    assert (row.name, row.team_size, row.one_liner) == ("Rocket Labs", 55, "new")


def test_unreviewed_company_is_upgraded_and_only_empty_fields_filled(session: Session) -> None:
    discovered(session, "found", "vc:a16z", website="https://mine.example")
    assert get(session, "found").review_status == "unreviewed"
    outcome = upsert(session, "found", name="New Name", website="https://yc.example", team_size=12)
    assert outcome == repo.YC_UPGRADED
    row = get(session, "found")
    assert (row.tier, row.review_status, row.source_list) == ("T1_STARTUP", "confirmed", "vc:a16z")
    assert (row.name, row.website, row.team_size) == ("Old Name", "https://mine.example", 12)


def test_a_tier_i_changed_by_hand_is_kept(session: Session) -> None:
    upsert(session, "rocket")
    get(session, "rocket").tier = core.Tier.OTHER.value  # what I would do in the DB
    session.flush()
    assert upsert(session, "rocket", team_size=70) == repo.YC_TIER_KEPT
    row = get(session, "rocket")
    assert (row.tier, row.review_status, row.team_size) == ("OTHER", "confirmed", 70)


def test_registry_companies_are_never_touched(session: Session) -> None:
    repo.sync_registry(
        session,
        [
            core.Company(
                slug="stripe", name="Stripe", tier=core.Tier.T1,
                india_presence=True, europe_presence=True, us_transfer_path=True,
            ),
            core.Company(
                slug="dropped", name="Dropped", tier=core.Tier.OTHER,
                india_presence=False, europe_presence=False, us_transfer_path=False,
            ),
        ],
    )  # fmt: skip
    assert upsert(session, "stripe", name="Renamed", team_size=9) == repo.YC_IN_REGISTRY
    # "dropped" is no longer in companies.yaml, but the registry added it: still mine
    assert upsert(session, "dropped", name="Renamed") == repo.YC_IN_REGISTRY
    stripe, dropped = get(session, "stripe"), get(session, "dropped")
    assert (stripe.name, stripe.tier, stripe.team_size) == ("Stripe", "T1", None)
    assert (dropped.name, dropped.tier) == ("Dropped", "OTHER")


def test_registry_slug_found_first_by_yc_is_protected(session: Session) -> None:
    discovered(session, "stripe", "yc")  # source_list stays "yc" after sync_registry
    assert upsert(session, "stripe", name="Renamed") == repo.YC_IN_REGISTRY
    assert get(session, "stripe").name == "Old Name"


def yc_company(slug: str) -> YcCompany:
    return YcCompany(slug, slug.title(), None, None, "F26", 3, None, None, frozenset({"India"}))


def test_preview_matches_apply_and_writes_nothing(session: Session) -> None:
    discovered(session, "found", "vc:a16z")
    upsert(session, "rocket")
    companies = [yc_company(s) for s in ("found", "rocket", "fresh", "stripe")]
    before = company_count(session)
    preview = IngestReport()
    preview_companies(session, companies, REGISTRY, preview)
    assert company_count(session) == before
    assert get(session, "found").review_status == "unreviewed"
    applied = IngestReport()
    apply_companies(session, companies, REGISTRY, applied)
    assert preview.outcomes == applied.outcomes
    assert dict(applied.outcomes) == {"upgraded": 1, "refreshed": 1, "new": 1, "in_registry": 1}


def test_apply_stores_and_refreshes_the_hiring_flag(session: Session) -> None:
    hiring = dataclasses.replace(yc_company("fresh"), is_hiring=True)
    apply_companies(session, [hiring], REGISTRY, IngestReport())
    assert get(session, "fresh").is_hiring is True
    apply_companies(session, [dataclasses.replace(hiring, is_hiring=False)], REGISTRY, IngestReport())
    session.expire_all()
    assert get(session, "fresh").is_hiring is False  # stopped hiring: refreshed on the next run


# --- recorded runs -----------------------------------------------------------------------------


def statuses(session: Session) -> list[str]:
    stmt = select(IngestRun.status).where(IngestRun.name == NAME).order_by(IngestRun.id)
    return list(session.execute(stmt).scalars())


def test_blocked_until_unblocked_and_failures_are_not_successes(session: Session) -> None:
    assert not ingest_runs.is_blocked(session, NAME)
    ingest_runs.finish(session, ingest_runs.start(session, NAME), ingest_runs.FAILED, {}, "x" * 999)
    assert ingest_runs.last_success(session, NAME) is None
    assert not ingest_runs.is_blocked(session, NAME)
    ingest_runs.finish(session, ingest_runs.start(session, NAME), ingest_runs.BLOCKED, {})
    ingest_runs.start(session, NAME)  # a run that never finished does not hide the block
    assert ingest_runs.is_blocked(session, NAME)
    assert not ingest_runs.is_blocked(session, "other")
    ingest_runs.unblock(session, NAME)
    assert not ingest_runs.is_blocked(session, NAME)
    errors = session.execute(select(IngestRun.error).where(IngestRun.status == "failed")).scalars()
    assert [len(e or "") for e in errors] == [ingest_runs.MAX_ERROR]


async def test_apply_records_the_run_and_writes(session: Session) -> None:
    with respx.mock() as mock:
        mock_site(mock, index_responder(BY_BATCH, []))
        async with PoliteClient(min_delay=0) as http:
            result = await ingest(
                session, http, config=CONFIG, registry_slugs=REGISTRY, today=TODAY, apply=True
            )
    assert (result.status, dict(result.report.outcomes)) == ("ok", {"new": 3})
    assert get(session, "fresh").yc_batch == "F26"
    run = session.scalars(select(IngestRun).where(IngestRun.name == NAME)).one()
    assert (run.status, run.error, run.finished_at is not None) == ("ok", None, True)
    assert run.counts["by_batch"] == {"F26": 1, "W24": 1, "W27": 1}
    assert run.counts["requests"] == 18
    assert ingest_runs.last_success(session, NAME) is not None


async def test_dry_run_with_a_database_previews_and_writes_nothing(session: Session) -> None:
    before = company_count(session)
    with respx.mock() as mock:
        mock_site(mock, index_responder(BY_BATCH, []))
        async with PoliteClient(min_delay=0) as http:
            result = await ingest(
                session, http, config=CONFIG, registry_slugs=REGISTRY, today=TODAY, apply=False
            )
    assert dict(result.report.outcomes) == {"new": 3}
    assert (company_count(session), statuses(session)) == (before, [])


async def test_a_block_is_recorded_and_stops_later_runs(session: Session) -> None:
    with respx.mock() as mock:
        mock.get(ROBOTS_URL).respond(200, text="User-agent: *\nDisallow: /companies")
        async with PoliteClient(min_delay=0) as http:
            note = await ingest_if_due(session, http, config=CONFIG, registry_slugs=REGISTRY, now=now_utc())
            assert note.startswith("yc: blocked, 0 companies")
            assert note.endswith("robots.txt now disallows /companies")
            again = await ingest_if_due(session, http, config=CONFIG, registry_slugs=REGISTRY, now=now_utc())
        calls = len(mock.calls)
    assert "--unblock" in again
    assert calls == 1  # the second run asked nothing
    assert statuses(session) == ["blocked"]


async def test_failed_run_writes_no_companies(session: Session) -> None:
    before = company_count(session)

    def broken(request: Any) -> Any:
        raise RuntimeError("boom")

    with respx.mock() as mock:
        mock_site(mock, broken)
        async with PoliteClient(min_delay=0) as http:
            result = await ingest(
                session, http, config=CONFIG, registry_slugs=REGISTRY, today=TODAY, apply=True
            )
    assert (result.status, result.error) == ("failed", "RuntimeError")
    assert company_count(session) == before
    assert statuses(session) == ["failed"]


async def test_not_due_after_a_success_and_off_without_config(session: Session) -> None:
    ingest_runs.finish(session, ingest_runs.start(session, NAME), ingest_runs.OK, {})
    async with PoliteClient(min_delay=0) as http:
        assert await ingest_if_due(session, http, config=CONFIG, registry_slugs=REGISTRY, now=now_utc()) == (
            "yc: not due"
        )
        off = await ingest_if_due(session, http, config=None, registry_slugs=REGISTRY, now=now_utc())
    assert off.startswith("yc: off")


def test_cli_dry_run_never_reads_ingest_run(
    session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run works on a database before migration 0010 (no ingest_run table)."""
    monkeypatch.setattr(yc_cli, "PoliteClient", partial(PoliteClient, min_delay=0))
    monkeypatch.setattr(yc_cli, "now_utc", lambda: datetime.combine(TODAY, time(9), tzinfo=UTC))
    session.execute(text("DROP TABLE ingest_run"))  # rolled back with the test's transaction
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(session.connection(), "before_cursor_execute", record)
    args = argparse.Namespace(dry_run=True, apply=False, unblock=False)
    with respx.mock() as mock:
        mock_site(mock, index_responder(BY_BATCH, []))
        assert yc_cli._with_db(session, args, CONFIG, REGISTRY) == 0
    assert statements  # the outcome preview did read the company table
    assert not [s for s in statements if "ingest_run" in s]
    out = capsys.readouterr().out
    assert "outcomes: new 3" in out
    assert "yc: ok, 3 companies from 3 batches" in out


# --- batched writes -----------------------------------------------------------------------------


def directory(n: int, **changes: Any) -> list[YcCompany]:
    base = YcCompany(
        slug="",
        name="",
        website="https://x.example",
        one_liner="x",
        yc_batch="W24",
        team_size=40,
        hq_location=None,
        niche=None,
        regions=frozenset({"Remote"}),
        is_hiring=True,
    )
    return [dataclasses.replace(base, slug=f"co-{i}", name=f"Co {i}", **changes) for i in range(n)]


def test_applying_500_companies_takes_a_handful_of_statements(session: Session) -> None:
    """Each statement is a round trip to the database: one per company made the step take 5 minutes."""
    statements: list[bool] = []

    def count(conn: Any, cursor: Any, statement: str, params: Any, context: Any, executemany: bool) -> None:
        statements.append(executemany)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", count)
    try:
        apply_companies(session, directory(500), REGISTRY, first := IngestReport())
        added = len(statements)
        statements.clear()
        apply_companies(session, directory(500), REGISTRY, again := IngestReport())
        unchanged = len(statements)
        statements.clear()
        apply_companies(session, directory(500, team_size=41, is_hiring=False), REGISTRY, IngestReport())
        changed = len(statements)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    assert first.outcomes == {repo.YC_NEW: 500}
    assert again.outcomes == {repo.YC_REFRESHED: 500}
    assert added <= 8
    assert unchanged <= 3
    assert changed <= 6


def test_team_size_history_gets_a_row_only_when_the_size_changes(session: Session) -> None:
    for size in (40, 40, 41, None, 40):
        apply_companies(session, directory(3, team_size=size), REGISTRY, IngestReport())
    sizes = session.scalars(
        select(CompanySize.team_size)
        .join(Company, Company.id == CompanySize.company_id)
        .where(Company.slug == "co-1")
        .order_by(CompanySize.id)
    ).all()
    assert sizes == [40, 41, 40]
