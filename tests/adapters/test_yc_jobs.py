"""The YC jobs page adapter on the live-fetched Revion pages (16-17 Dec 2026, trimmed: founder
profiles, logos and long company text removed)."""

import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from jobagent.adapters import build_source
from jobagent.adapters.yc_jobs import (
    DetailBudget,
    YcJobsSource,
    YcPageError,
    created_at,
    markdown_to_text,
    min_experience,
    page_props,
    parse_salary,
)
from jobagent.core.contracts import JobSource
from jobagent.core.http import BlockedError, FetchError, PoliteClient
from jobagent.core.models import Company, Platform, Salary, SearchSpec, SourceConfig, Tier
from jobagent.pipeline.normalize import normalize

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "yc"
LIST_URL = "https://www.ycombinator.com/companies/revion/jobs"
JOB_URL = "https://www.ycombinator.com/companies/revion/jobs/bThXRcL-founding-engineer"
SPEC = SearchSpec(keywords=[], countries=[])
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
FOUNDING, SWEDISH = "123479", "123110"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def with_postings(page: str, postings: list[dict[str, Any]]) -> str:
    """The same list page with other postings (e.g. none: a company with zero open roles)."""
    data = json.loads(html.unescape(re.search(r'data-page="([^"]*)"', page).group(1)))  # type: ignore[union-attr]
    data["props"]["jobPostings"] = postings
    return re.sub(
        r'data-page="[^"]*"', lambda _: f'data-page="{html.escape(json.dumps(data), quote=True)}"', page
    )


@pytest.fixture
def revion() -> Company:
    return Company(
        slug="revion",
        name="Revion",
        tier=Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[SourceConfig(platform=Platform.YC, tenant="revion")],
    )


def source(company: Company, http: PoliteClient, budget: DetailBudget | None = None) -> YcJobsSource:
    return YcJobsSource(company, company.sources[0], http, details=budget, now=lambda: NOW)


async def collect(src: YcJobsSource) -> list[Any]:
    return [job async for job in src.search(SPEC, frozenset())]


def test_registered_and_is_a_job_source(revion: Company, http: PoliteClient) -> None:
    built = build_source(revion, revion.sources[0], http)
    assert isinstance(built, YcJobsSource)
    assert isinstance(built, JobSource)
    assert built.full_listing


@respx.mock
async def test_list_page_fields(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=fixture("revion_jobs.html")))
    jobs = await collect(source(revion, http))
    assert [j.source_job_id for j in jobs] == [FOUNDING, SWEDISH]
    founding = jobs[0]
    assert founding.title == "Founding Engineer"
    assert str(founding.url) == JOB_URL  # the YC job page ...
    assert all(
        "workatastartup" not in str(j.url) and "account." not in str(j.url) for j in jobs
    )  # never apply
    assert founding.location_raw == "London, England, GB / Remote"
    assert founding.salary == Salary(min=90_000, max=150_000, currency="GBP")
    assert founding.pay_text is None  # parsed: the digest formats the structured salary
    assert founding.min_yoe is None  # "Any (new grads ok)": unknown, never 0
    assert founding.visa_text == "US citizenship/visa not required"
    assert founding.posted_at == datetime(2026, 11, 18, tzinfo=UTC)  # "28 days" before 16 Dec
    assert not founding.has_description  # the list page has none


@respx.mock
async def test_normalized_countries(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=fixture("revion_jobs.html")))
    founding, swedish = [normalize(j, source="yc:revion") for j in await collect(source(revion, http))]
    assert founding.country == "GB"
    assert founding.remote
    assert swedish.countries == ("GB", "SE")
    assert swedish.country is None
    assert founding.salary == Salary(min=90_000, max=150_000, currency="GBP")


@respx.mock
async def test_zero_jobs_page(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(
        return_value=httpx.Response(200, text=with_postings(fixture("revion_jobs.html"), []))
    )
    assert await collect(source(revion, http)) == []


@respx.mock
async def test_details_from_job_page(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=fixture("revion_jobs.html")))
    page = respx.get(JOB_URL).mock(return_value=httpx.Response(200, text=fixture("revion_job.html")))
    budget = DetailBudget(remaining=5)
    src = source(revion, http, budget)
    await collect(src)
    detail = await src.get_details(FOUNDING)
    assert detail.description_text.startswith("About Revion\n\nRevion is building")
    assert "##" not in detail.description_text
    assert "**" not in detail.description_text
    assert detail.min_yoe is None
    assert await src.get_details(FOUNDING) == detail  # cached: one page, one budget unit
    assert page.call_count == 1
    assert budget.used == 1


@respx.mock
async def test_details_refused_without_budget(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=fixture("revion_jobs.html")))
    page = respx.get(JOB_URL).mock(return_value=httpx.Response(200, text=fixture("revion_job.html")))
    for budget in (
        None,
        DetailBudget(remaining=0),
        DetailBudget(remaining=5, deadline=0.0, clock=lambda: 1.0),
    ):
        src = source(revion, http, budget)
        await collect(src)
        with pytest.raises(FetchError, match="budget"):
            await src.get_details(FOUNDING)
    assert page.call_count == 0


async def test_details_need_this_runs_listing(revion: Company, http: PoliteClient) -> None:
    with pytest.raises(FetchError, match="listing"):
        await source(revion, http, DetailBudget(remaining=5)).get_details(FOUNDING)


@respx.mock
async def test_404_is_a_fetch_error_with_status(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError) as caught:
        await collect(source(revion, http))
    assert caught.value.status == 404
    assert not isinstance(caught.value, BlockedError)


@respx.mock
async def test_403_is_blocked(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(403))
    with pytest.raises(BlockedError):
        await collect(source(revion, http))


@respx.mock
async def test_challenge_page_is_blocked(revion: Company, http: PoliteClient) -> None:
    body = "<html><title>Just a moment...</title><div class='cf-challenge'></div></html>"
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=body))
    with pytest.raises(BlockedError, match="challenge"):
        await collect(source(revion, http))


@respx.mock
async def test_login_wall_redirect_is_blocked(revion: Company, http: PoliteClient) -> None:
    login = "https://account.ycombinator.com/authenticate?continue=x"
    respx.get(LIST_URL).mock(return_value=httpx.Response(302, headers={"Location": login}))
    respx.get(login).mock(return_value=httpx.Response(200, text="<html>Sign in</html>"))
    with pytest.raises(BlockedError, match="login wall"):
        await collect(source(revion, http))


@respx.mock
async def test_unexpected_page_is_a_page_error(revion: Company, http: PoliteClient) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text="<html><body>new layout</body></html>"))
    with pytest.raises(YcPageError):
        await collect(source(revion, http))


def test_page_props_checks_the_component() -> None:
    assert page_props(fixture("revion_jobs.html"), "WaasShowJobsPage")["company"]["slug"] == "revion"
    with pytest.raises(YcPageError):
        page_props(fixture("revion_job.html"), "WaasShowJobsPage")


@pytest.mark.parametrize(
    ("text", "salary"),
    [
        ("£90K - £150K GBP", Salary(min=90_000, max=150_000, currency="GBP")),
        ("$150K - $275K", Salary(min=150_000, max=275_000, currency="USD")),
        ("€60K - €80K", Salary(min=60_000, max=80_000, currency="EUR")),
        ("₹20L - ₹30L", None),  # lakh is not a unit we read: kept as pay text
        ("$120K", Salary(min=120_000, max=120_000, currency="USD")),
        ("$1.2M - $1.5M", Salary(min=1_200_000, max=1_500_000, currency="USD")),
        ("90K - 150K CAD", Salary(min=90_000, max=150_000, currency="CAD")),
        ("$120,000 - $150,000", Salary(min=120_000, max=150_000, currency="USD")),
        ("20 - 30 LPA INR", None),  # a figure under 1,000: misread units
        ("90K - 150K", None),  # no currency
        ("Competitive", None),
        ("$200K - $100K", None),  # min above max
        ("", None),
        (None, None),
    ],
)
def test_parse_salary(text: str | None, salary: Salary | None) -> None:
    assert parse_salary(text) == salary


@pytest.mark.parametrize(
    ("value", "years"),
    [
        ("Any (new grads ok)", None),
        ("3+ years", 3),
        ("1+ year", 1),
        ("6+ years", 6),
        ("Senior", None),
        (None, None),
    ],
)
def test_min_experience(value: Any, years: int | None) -> None:
    assert min_experience(value) == years


@pytest.mark.parametrize(
    ("value", "posted"),
    [
        ("28 days", datetime(2026, 11, 18, tzinfo=UTC)),
        ("1 day", datetime(2026, 12, 15, tzinfo=UTC)),
        ("about 1 month", datetime(2026, 11, 16, tzinfo=UTC)),
        ("2 weeks", datetime(2026, 12, 2, tzinfo=UTC)),
        ("3 hours", datetime(2026, 12, 16, tzinfo=UTC)),
        ("a year", datetime(2025, 12, 16, tzinfo=UTC)),
        ("recently", None),
        (None, None),
    ],
)
def test_created_at(value: Any, posted: datetime | None) -> None:
    assert created_at(value, NOW) == posted


def test_markdown_to_text() -> None:
    md = "## About\n\nWe **build** [tools](https://x.example) for *you*.\n> quote"
    assert markdown_to_text(md) == "About\n\nWe build tools for you.\nquote"
