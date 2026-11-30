"""Company tier policy against the test database: YC confirmed, others unreviewed, registry wins."""

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.db import repo
from jobagent.db.models import Company
from jobagent.digest.select import select_digest
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import startup
from tests.db.test_digest_store import HASH, TODAY, job, rank, seed

pytestmark = needs_db


def get(session: Session, slug: str) -> Company:
    session.expire_all()
    return session.scalars(select(Company).where(Company.slug == slug)).one()


def test_yc_companies_are_confirmed_t1_startups(session: Session) -> None:
    repo.add_discovered_company(
        session,
        slug="rocket",
        name="Rocket",
        source_list="yc",
        suggested_tier=core.Tier.OTHER,
        yc_batch="W26",
    )
    row = get(session, "rocket")
    assert (row.tier, row.review_status, row.source_list, row.yc_batch) == (
        "T1_STARTUP",
        "confirmed",
        "yc",
        "W26",
    )


def test_other_sources_are_unreviewed_with_the_suggested_tier(session: Session) -> None:
    repo.add_discovered_company(
        session,
        slug="found",
        name="Found",
        source_list="vc:a16z",
        suggested_tier=core.Tier.OTHER,
        niche="devtools",
    )
    row = get(session, "found")
    assert (row.tier, row.review_status, row.niche) == ("OTHER", "unreviewed", "devtools")
    assert [c.slug for c in repo.unreviewed_companies(session)] == ["found"]


def test_rediscovery_by_a_non_yc_source_fills_empty_fields_only(session: Session) -> None:
    repo.add_discovered_company(
        session, slug="found", name="Found", source_list="vc:a16z", suggested_tier=core.Tier.OTHER
    )
    again = repo.add_discovered_company(
        session,
        slug="found",
        name="Found",
        source_list="vc:sequoia",
        suggested_tier=core.Tier.T1,
        website="https://found.example",
        one_liner="Builds things.",
    )
    row = get(session, "found")
    assert row.id == again
    assert (row.tier, row.review_status, row.source_list) == ("OTHER", "unreviewed", "vc:a16z")
    assert (row.website, row.one_liner) == ("https://found.example", "Builds things.")


def test_yc_finding_an_unreviewed_company_upgrades_it(session: Session) -> None:
    repo.add_discovered_company(
        session, slug="found", name="Found", source_list="vc:a16z", suggested_tier=core.Tier.OTHER
    )
    repo.add_discovered_company(
        session, slug="found", name="Found", source_list="yc", suggested_tier=core.Tier.OTHER, yc_batch="W26"
    )
    row = get(session, "found")
    assert (row.tier, row.review_status) == ("T1_STARTUP", "confirmed")
    assert (row.source_list, row.yc_batch) == ("vc:a16z", "W26")  # provenance kept; empty field filled
    assert repo.unreviewed_companies(session) == []


def test_yc_never_downgrades_a_company_i_confirmed(session: Session) -> None:
    repo.add_discovered_company(
        session, slug="found", name="Found", source_list="vc:a16z", suggested_tier=core.Tier.OTHER
    )
    repo.confirm_company(session, "found", core.Tier.T1)  # I made it Tier 1
    repo.add_discovered_company(
        session, slug="found", name="Found", source_list="yc", suggested_tier=core.Tier.OTHER
    )
    row = get(session, "found")
    assert (row.tier, row.review_status) == ("T1", "confirmed")


def test_yc_never_touches_a_registry_company(session: Session) -> None:
    openai = core.Company(
        slug="openai",
        name="OpenAI",
        tier=core.Tier.OTHER,
        india_presence=True,
        europe_presence=True,
        us_transfer_path=True,
        sources=[core.SourceConfig(platform=core.Platform.ASHBY, tenant="openai")],
    )
    repo.sync_registry(session, [openai])
    repo.add_discovered_company(
        session, slug="openai", name="OpenAI Inc", source_list="yc", suggested_tier=core.Tier.T1_STARTUP
    )
    row = get(session, "openai")
    assert (row.name, row.tier, row.review_status, row.source_list) == (
        "OpenAI",
        "OTHER",
        "confirmed",
        "registry",
    )


def test_discovery_never_overwrites_a_registry_company(session: Session) -> None:
    stripe = core.Company(
        slug="stripe",
        name="Stripe",
        tier=core.Tier.T1,
        india_presence=False,
        europe_presence=True,
        us_transfer_path=True,
        sources=[core.SourceConfig(platform=core.Platform.GREENHOUSE, tenant="stripe")],
    )
    repo.sync_registry(session, [stripe])
    repo.add_discovered_company(
        session, slug="stripe", name="Stripe Inc", source_list="vc:sequoia", suggested_tier=core.Tier.OTHER
    )
    row = get(session, "stripe")
    assert (row.name, row.tier, row.review_status, row.source_list) == (
        "Stripe",
        "T1",
        "confirmed",
        "registry",
    )


def test_the_registry_confirms_a_company_found_earlier(session: Session) -> None:
    repo.add_discovered_company(
        session, slug="acme", name="Acme", source_list="vc:accel", suggested_tier=core.Tier.OTHER
    )
    acme = core.Company(
        slug="acme",
        name="Acme",
        tier=core.Tier.T1_STARTUP,
        india_presence=True,
        europe_presence=False,
        us_transfer_path=False,
        sources=[core.SourceConfig(platform=core.Platform.ASHBY, tenant="acme")],
    )
    repo.sync_registry(session, [acme])
    row = get(session, "acme")
    assert (row.tier, row.review_status, row.source_list) == ("T1_STARTUP", "confirmed", "vc:accel")
    assert repo.unreviewed_companies(session) == []


def test_confirm_company_sets_my_tier(session: Session) -> None:
    startup(session, "found", source="vc:a16z")
    repo.confirm_company(session, "found", core.Tier.T1_STARTUP)
    row = get(session, "found")
    assert (row.tier, row.review_status) == ("T1_STARTUP", "confirmed")
    with pytest.raises(KeyError):
        repo.confirm_company(session, "nope", core.Tier.T1)


def test_review_status_is_checked_by_the_database(session: Session) -> None:
    with pytest.raises(IntegrityError), session.begin_nested():
        session.execute(
            text("INSERT INTO company (slug, name, tier, review_status) VALUES ('x', 'X', 'OTHER', 'maybe')")
        )


def test_unreviewed_companies_jobs_never_reach_the_digest(session: Session) -> None:
    ids = seed(session, {"acme": [job("acme", "1")]})
    rank(session, ids[("acme", "1")], 90, "High")
    assert select_digest(session, HASH, TODAY) is not None
    session.execute(text("UPDATE company SET review_status = 'unreviewed' WHERE slug = 'acme'"))
    assert select_digest(session, HASH, TODAY) is None
