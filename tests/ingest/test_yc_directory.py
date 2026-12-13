"""YC directory ingestion without a database: batches, robots.txt, the page, the index, filters, mapping.

Fixtures (tests/fixtures/yc/) are trimmed from one live read on 12 Dec 2026; the search key is a fake.
"""

import base64
import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from jobagent.core.clock import NaiveDatetimeError
from jobagent.core.http import USER_AGENT, PoliteClient
from jobagent.core.models import NewestBatchRules, YcDirectoryConfig
from jobagent.core.robots import ROBOT_NAME, looks_like_challenge, robots_allows
from jobagent.db.ingest_runs import is_due
from jobagent.ingest.yc_directory import (
    INDEX,
    MAX_REQUESTS,
    PAGE_PATH,
    PAGE_URL,
    ROBOTS_URL,
    Batch,
    Budget,
    DirectoryBlockedError,
    DirectoryChangedError,
    IngestReport,
    RequestBudgetError,
    fetch_companies,
    ingest,
    keep_reason,
    niche,
    parse_batch,
    read_algolia_config,
    region_buckets,
    select_batches,
    to_company,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "yc"
ROBOTS = (FIXTURES / "robots.txt").read_text()
PAGE = (FIXTURES / "companies.html").read_text()
BATCHES = json.loads((FIXTURES / "algolia_batches.json").read_text())
HITS = json.loads((FIXTURES / "algolia_hits.json").read_text())["hits"]
INDEX_URL = f"https://testapp123-dsn.algolia.net/1/indexes/{INDEX}"
TODAY = date(2026, 12, 12)  # the day of the live read
CONFIG = YcDirectoryConfig()


def codes(batches: list[Batch]) -> list[str]:
    return [b.code for b in batches]


def plan_for(names: list[str], today: date, **config: Any) -> tuple[list[str], list[str]]:
    plan = select_batches(names, today, YcDirectoryConfig(**config))
    return codes(plan.relaxed), codes(plan.strict)


# --- batches -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "year", "month", "code"),
    [
        ("Winter 2024", 2024, 1, "W24"),
        ("Spring 2025", 2025, 4, "X25"),
        ("Summer 2026", 2026, 7, "S26"),
        ("Fall 2026", 2026, 10, "F26"),
        ("  fall   2026 ", 2026, 10, "F26"),
        ("W24", 2024, 1, "W24"),
        ("X25", 2025, 4, "X25"),
        ("Sp25", 2025, 4, "X25"),
        ("S26", 2026, 7, "S26"),
        ("f26", 2026, 10, "F26"),
    ],
)
def test_parse_batch_handles_all_four_seasons(name: str, year: int, month: int, code: str) -> None:
    batch = parse_batch(name)
    assert batch is not None
    assert (batch.year, batch.month, batch.code) == (year, month, code)


@pytest.mark.parametrize("name", ["Unspecified", "", "Autumn 2026", "Winter 26", "Q24", "W2024", "Fall"])
def test_parse_batch_rejects_anything_else(name: str) -> None:
    assert parse_batch(name) is None


def test_batches_sort_by_start_across_seasons() -> None:
    names = ["Fall 2025", "Winter 2026", "Spring 2025", "Summer 2025", "Spring 2026"]
    batches = sorted(b for b in map(parse_batch, names) if b is not None)
    assert codes(batches) == ["X25", "S25", "F25", "W26", "X26"]


def test_live_batch_list_splits_into_newest_upcoming_and_a_4_year_window() -> None:
    relaxed, strict = plan_for(list(BATCHES["facets"]["batch"]), TODAY)
    assert relaxed == ["S26", "F26", "W27", "S27"]  # 2 newest started (Summer, Fall) + upcoming
    assert strict == ["W23", "S23", "W24", "S24", "F24", "W25", "X25", "S25", "F25", "W26", "X26"]


def test_window_starts_batch_years_before_today() -> None:
    names = ["Winter 2022", "Spring 2022", "Summer 2022", "Fall 2022", "Winter 2023", "Winter 2026"]
    # 2026-05-01 - 4 years = 2022-05-01: Winter and Spring 2022 started before it
    relaxed, strict = plan_for(names, date(2026, 5, 1), newest_batches=1)
    assert (relaxed, strict) == (["W26"], ["S22", "F22", "W23"])
    _, strict = plan_for(names, date(2026, 4, 30), newest_batches=1)
    assert strict == ["X22", "S22", "F22", "W23"]  # a day earlier: Spring 2022 (Apr) is inside


def test_latest_two_with_spring_and_fall() -> None:
    names = ["Fall 2025", "Winter 2026", "Spring 2026", "Summer 2026"]
    relaxed, strict = plan_for(names, date(2026, 5, 15))  # Spring started, Summer not yet
    assert (relaxed, strict) == (["W26", "X26", "S26"], ["F25"])
    relaxed, strict = plan_for([*names, "Fall 2026"], date(2026, 10, 1))  # Fall starts today
    assert (relaxed, strict) == (["S26", "F26"], ["F25", "W26", "X26"])


def test_latest_two_across_a_year_boundary() -> None:
    names = ["Summer 2026", "Fall 2026", "Winter 2027", "Spring 2027"]
    relaxed, strict = plan_for(names, date(2026, 12, 31))
    assert (relaxed, strict) == (["S26", "F26", "W27", "X27"], [])
    relaxed, strict = plan_for(names, date(2027, 1, 1))  # Winter 2027 has started
    assert (relaxed, strict) == (["F26", "W27", "X27"], ["S26"])


def test_newest_batches_zero_leaves_only_upcoming_relaxed() -> None:
    relaxed, strict = plan_for(["Fall 2026", "Winter 2027"], TODAY, newest_batches=0)
    assert (relaxed, strict) == (["W27"], ["F26"])


# --- robots.txt --------------------------------------------------------------------------------


def test_robot_name_is_the_user_agent_product_token() -> None:
    assert USER_AGENT.startswith(f"{ROBOT_NAME}/")


def test_live_robots_allows_the_page_but_not_filtered_page_urls() -> None:
    assert robots_allows(ROBOTS, PAGE_PATH)
    assert not robots_allows(ROBOTS, "/companies?batch=W24")
    assert robots_allows(ROBOTS, "/library?categories=Startups")
    assert not robots_allows(ROBOTS, "/library?q=x")
    assert not robots_allows(ROBOTS, "/verify/abc")


@pytest.mark.parametrize(
    ("robots", "allowed"),
    [
        ("User-agent: *\nDisallow: /companies", False),
        ("User-agent: *\nDisallow: /companies*", False),
        ("User-agent: *\nDisallow: /", False),
        ("User-agent: *\nDisallow: /companies?*", True),
        ("User-agent: *\nDisallow: /companies$", False),
        ("User-agent: *\nDisallow: /companies/$", True),
        ("User-agent: *\nDisallow: /companies\nAllow: /companies", True),  # tie: Allow wins
        ("User-agent: *\nDisallow: /\nAllow: /companies", True),  # longer pattern wins
        ("User-agent: jobagent\nDisallow: /companies\n\nUser-agent: *\nAllow: /", False),
        ("User-agent: JobAgent\nAllow: /\n\nUser-agent: *\nDisallow: /", True),  # named group wins
        ("User-agent: otherbot\nDisallow: /\n\nUser-agent: *\nAllow: /", True),
        ("User-agent: a\nUser-agent: jobagent\nDisallow: /companies  # comment", False),
        ("", True),
    ],
)
def test_robots_rules(robots: str, allowed: bool) -> None:
    assert robots_allows(robots, PAGE_PATH) is allowed


# --- the page ----------------------------------------------------------------------------------


def test_reads_app_id_and_key_from_the_page_and_never_prints_the_key() -> None:
    config = read_algolia_config(PAGE)
    assert (config.app_id, config.index) == ("TESTAPP123", INDEX)
    assert config.api_key
    assert config.api_key not in repr(config)


def test_page_without_algolia_opts_is_a_change() -> None:
    with pytest.raises(DirectoryChangedError):
        read_algolia_config("<html><script>window.Other = {};</script></html>")
    with pytest.raises(DirectoryChangedError):
        read_algolia_config('<script>window.AlgoliaOpts = {"app": "A1", "key": ""};</script>')
    with pytest.raises(DirectoryChangedError):
        read_algolia_config('<script>window.AlgoliaOpts = {"app": "a.b", "key": "k"};</script>')


def test_key_restricted_to_another_index_is_a_change() -> None:
    key = base64.b64encode(b"f" * 64 + b"restrictIndices=SomethingElse").decode()
    page = f'<script>window.AlgoliaOpts = {{"app": "A1", "key": "{key}"}};</script>'
    with pytest.raises(DirectoryChangedError):
        read_algolia_config(page)


def test_unrestricted_or_opaque_key_is_accepted() -> None:
    page = '<script>window.AlgoliaOpts = {"app": "A1", "key": "plainkey!"};</script>'
    assert read_algolia_config(page).app_id == "A1"


def test_challenge_pages_are_detected() -> None:
    assert looks_like_challenge("<title>Just a moment...</title>")
    assert looks_like_challenge('<script src="/cdn-cgi/challenge-platform/x.js"></script>')
    assert not looks_like_challenge(PAGE)


# --- filters and mapping -----------------------------------------------------------------------


def hit(slug: str, batch: str = "Winter 2024", /, **fields: Any) -> dict[str, Any]:
    base = {
        "slug": slug,
        "name": slug.title(),
        "batch": batch,
        "status": "Active",
        "isHiring": True,
        "team_size": 50,
        "regions": ["India"],
        "industry": "B2B",
        "subindustry": "B2B -> Infrastructure",
        "website": f"https://{slug}.example",
    }
    return base | fields


@pytest.mark.parametrize(
    ("fields", "strict", "reason"),
    [
        ({}, True, None),
        ({"status": "Inactive"}, True, "not_active"),
        ({"status": "Acquired"}, False, "not_active"),
        ({"status": "Public"}, False, "not_active"),
        ({"isHiring": False}, True, "not_hiring"),
        ({"isHiring": False}, False, None),  # newest batches: hiring optional
        ({"team_size": 9}, True, "team_size"),
        ({"team_size": 10}, True, None),
        ({"team_size": 500}, True, None),
        ({"team_size": 501}, True, "team_size"),
        ({"team_size": None}, True, "team_size"),
        ({"team_size": True}, True, "team_size"),
        ({"team_size": 2}, False, None),  # newest batches: any size
        ({"team_size": None}, False, None),
    ],
)
def test_keep_rules(fields: dict[str, Any], strict: bool, reason: str | None) -> None:
    assert keep_reason(hit("acme", **fields), strict=strict, config=CONFIG) == reason


def test_newest_rules_can_be_tightened() -> None:
    config = YcDirectoryConfig(newest_rules=NewestBatchRules(any_size=False, hiring_required=True))
    assert keep_reason(hit("a", isHiring=False), strict=False, config=config) == "not_hiring"
    assert keep_reason(hit("a", team_size=3), strict=False, config=config) == "team_size"


def test_maps_a_live_hit() -> None:
    groww = next(h for h in HITS if h["slug"] == "groww")
    company = to_company(groww)
    assert company is not None
    assert (company.slug, company.name, company.yc_batch) == ("groww", "Groww", "W18")
    assert (company.website, company.team_size) == ("https://groww.in", 1050)
    assert company.hq_location == "Bengaluru, KA, India"
    assert company.niche == "Asset Management"
    assert company.one_liner
    assert region_buckets(company.regions) == ["india"]
    assert company.is_hiring is groww["isHiring"]


@pytest.mark.parametrize(("value", "expected"), [(True, True), (False, False), (None, None), ("yes", None)])
def test_maps_the_hiring_flag(value: Any, expected: bool | None) -> None:
    company = to_company(hit("acme", isHiring=value))
    assert company is not None
    assert company.is_hiring is expected


def test_every_live_hit_maps() -> None:
    companies = [to_company(h) for h in HITS]
    assert all(c is not None for c in companies)
    coinbase = next(c for c in companies if c is not None and c.slug == "coinbase")
    assert coinbase.hq_location == "Los Angeles, CA, USA"  # first of several locations
    assert region_buckets(coinbase.regions) == ["us_canada", "remote"]


@pytest.mark.parametrize(
    "fields",
    [{"slug": "Bad Slug"}, {"slug": ""}, {"slug": None}, {"name": " "}, {"batch": "Unspecified"}],
)
def test_unusable_hits_map_to_none(fields: dict[str, Any]) -> None:
    assert to_company(hit("acme", **fields)) is None


def test_mapping_cleans_fields() -> None:
    company = to_company(
        hit("acme", website="javascript:alert(1)", team_size=-3, one_liner="x" * 400, all_locations=None)
    )
    assert company is not None
    assert (company.website, company.team_size, company.hq_location) == (None, None, None)
    assert company.one_liner == "x" * 300


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, "Infrastructure"),
        ({"subindustry": None, "tags": ["B2B", "Developer Tools"]}, "Developer Tools"),
        ({"subindustry": "B2B", "tags": []}, "B2B"),
        ({"subindustry": None, "tags": None, "industry": "Unspecified"}, None),
    ],
)
def test_niche_from_industry_tags(fields: dict[str, Any], expected: str | None) -> None:
    assert niche(hit("acme", **fields)) == expected


def test_region_buckets() -> None:
    assert region_buckets(frozenset({"Germany", "Europe"})) == ["europe"]
    assert region_buckets(frozenset({"United Kingdom"})) == ["europe"]
    assert region_buckets(frozenset({"Brazil"})) == ["other"]
    assert region_buckets(frozenset()) == ["other"]


# --- the index: requests, limits, stop rule ----------------------------------------------------


def test_budget_refuses_past_the_cap() -> None:
    budget = Budget(cap=2)
    budget.spend()
    budget.spend()
    with pytest.raises(RequestBudgetError):
        budget.spend()
    assert MAX_REQUESTS == 25


Responder = Callable[[httpx.Request], httpx.Response]


def index_responder(
    by_batch: dict[str, list[dict[str, Any]]], seen: list[dict[str, Any]], nb_pages: int = 1
) -> Responder:
    """The index: the batch facet for hitsPerPage=0, else the hits of the batch in facetFilters."""

    def respond(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params)
        if params["hitsPerPage"] == "0":
            return httpx.Response(200, json=BATCHES)
        filters = json.loads(params["facetFilters"])
        batch = filters[0][0].removeprefix("batch:")
        return httpx.Response(200, json={"hits": by_batch.get(batch, []), "nbPages": nb_pages})

    return respond


def mock_site(
    mock: respx.MockRouter, responder: Responder, *, robots: str = ROBOTS, page: str = PAGE
) -> None:
    mock.get(ROBOTS_URL).respond(200, text=robots)
    mock.get(PAGE_URL).respond(200, text=page)
    mock.get(INDEX_URL).mock(side_effect=responder)


BY_BATCH = {
    "Fall 2026": [hit("fresh", "Fall 2026", isHiring=False, team_size=3)],  # relaxed: kept
    "Winter 2027": [hit("upcoming", "Winter 2027", team_size=None, regions=["Germany", "Europe"])],
    "Winter 2024": [
        hit("steady", "Winter 2024"),
        hit("tiny", "Winter 2024", team_size=4),
        hit("quiet", "Winter 2024", isHiring=False),
        hit("fresh", "Winter 2024"),  # the same slug again
        hit("Bad Slug", "Winter 2024"),
    ],
}


async def test_fetch_queries_each_batch_once_with_the_right_filters() -> None:
    seen: list[dict[str, Any]] = []
    report = IngestReport()
    with respx.mock(assert_all_called=True) as mock:
        mock_site(mock, index_responder(BY_BATCH, seen))
        async with PoliteClient(min_delay=0) as http:
            companies = await fetch_companies(http, CONFIG, TODAY, report)
        site_calls = [c.request for c in mock.calls if c.request.url.host == "www.ycombinator.com"]
    assert [str(r.url) for r in site_calls] == [ROBOTS_URL, PAGE_URL]  # never /companies?...
    assert all(r.headers["user-agent"] == USER_AGENT for r in site_calls)
    assert sorted(c.slug for c in companies) == ["fresh", "steady", "upcoming"]
    assert report.requests == 3 + 4 + 11 <= MAX_REQUESTS  # robots, page, facet + one per batch
    assert report.relaxed_batches == ["S26", "F26", "W27", "S27"]
    assert dict(report.by_batch) == {"F26": 1, "W27": 1, "W24": 1}
    assert dict(report.by_region) == {"india": 2, "europe": 1}
    assert dict(report.skipped) == {"team_size": 1, "not_hiring": 1, "duplicate": 1, "unusable": 1}
    queries = {json.loads(p["facetFilters"])[0][0]: json.loads(p["facetFilters"]) for p in seen[1:]}
    assert queries["batch:Fall 2026"] == [["batch:Fall 2026"], ["status:Active"]]
    assert queries["batch:Winter 2024"] == [["batch:Winter 2024"], ["status:Active"], ["isHiring:true"]]
    assert all(p["x-algolia-application-id"] == "TESTAPP123" for p in seen)
    assert all(p["page"] == "0" for p in seen[1:])


async def test_extra_pages_only_when_needed_and_capped() -> None:
    seen: list[dict[str, Any]] = []
    with respx.mock() as mock:
        mock_site(mock, index_responder({}, seen, nb_pages=50))
        async with PoliteClient(min_delay=0) as http:
            report = IngestReport()
            with pytest.raises(RequestBudgetError):
                await fetch_companies(http, CONFIG, TODAY, report)
        calls = len(mock.calls)
    assert report.requests == MAX_REQUESTS == calls


@pytest.mark.parametrize(
    ("robots", "page_status", "page", "index_status"),
    [
        ("User-agent: *\nDisallow: /companies", 200, PAGE, 200),
        (ROBOTS, 403, PAGE, 200),
        (ROBOTS, 200, "<title>Just a moment...</title>", 200),
        (ROBOTS, 200, PAGE, 403),
    ],
    ids=["robots", "page-403", "challenge", "index-403"],
)
async def test_stop_rule(robots: str, page_status: int, page: str, index_status: int) -> None:
    with respx.mock(assert_all_called=False) as mock:
        robots_route = mock.get(ROBOTS_URL).respond(200, text=robots)
        page_route = mock.get(PAGE_URL).respond(page_status, text=page)
        index_route = mock.get(INDEX_URL).respond(index_status, json=BATCHES)
        async with PoliteClient(min_delay=0) as http:
            with pytest.raises(DirectoryBlockedError):
                await fetch_companies(http, CONFIG, TODAY, IngestReport())
    assert robots_route.call_count == 1
    assert page_route.call_count == (0 if robots != ROBOTS else 1)  # robots first: page never asked
    assert index_route.call_count == (1 if index_status == 403 else 0)  # 403 is not retried


async def test_dry_run_without_a_database_reports_counts_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    seen: list[dict[str, Any]] = []
    with respx.mock() as mock:
        mock_site(mock, index_responder(BY_BATCH, seen))
        async with PoliteClient(min_delay=0) as http:
            result = await ingest(
                None, http, config=CONFIG, registry_slugs=frozenset(), today=TODAY, apply=False
            )
    assert (result.status, result.report.kept, dict(result.report.outcomes)) == ("ok", 3, {})
    assert "yc: ok, 3 companies from 3 batches (no changes), 18 requests" in caplog.text
    key = read_algolia_config(PAGE).api_key
    assert key not in caplog.text
    assert "Steady" not in caplog.text
    assert "steady" not in caplog.text


async def test_blocked_and_failed_ingestions_never_raise() -> None:
    with respx.mock() as mock:
        mock.get(ROBOTS_URL).respond(403)  # robots.txt itself refused
        async with PoliteClient(min_delay=0) as http:
            blocked = await ingest(
                None, http, config=CONFIG, registry_slugs=frozenset(), today=TODAY, apply=False
            )
    assert (blocked.status, blocked.error) == ("blocked", "HTTP 403 from ycombinator.com")
    with respx.mock() as mock:
        mock_site(mock, lambda _: httpx.Response(200, text="not json"))
        async with PoliteClient(min_delay=0) as http:
            failed = await ingest(
                None, http, config=CONFIG, registry_slugs=frozenset(), today=TODAY, apply=False
            )
    assert failed.status == "failed"
    assert failed.error is not None
    assert "not json" not in failed.error


async def test_apply_needs_a_session() -> None:
    async with PoliteClient(min_delay=0) as http:
        with pytest.raises(ValueError, match="session"):
            await ingest(None, http, config=CONFIG, registry_slugs=frozenset(), today=TODAY, apply=True)


# --- cadence -----------------------------------------------------------------------------------


def test_due_once_a_day_with_slack_for_an_early_timer() -> None:
    last = datetime(2026, 12, 11, 1, 17, tzinfo=UTC)  # the 06:47 IST run
    assert is_due(None, last, 24)
    assert not is_due(last, last + timedelta(hours=11), 24)  # the 17:47 IST run the same day
    assert is_due(last, last + timedelta(hours=22), 24)  # next morning, a little early
    assert not is_due(last, last + timedelta(hours=21, minutes=59), 24)
    with pytest.raises(NaiveDatetimeError):
        is_due(last.replace(tzinfo=None), last + timedelta(days=2), 24)
