"""The YC job pages step's network part (no database): rotation order, the time budget, robots.txt,
the host stop on a block, 404s, and which job pages are fetched."""

import asyncio
import html
import itertools
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from jobagent.core.http import PoliteClient
from jobagent.core.models import Company, Platform, SearchSpec, SourceConfig, Tier
from jobagent.db.yc_jobs import YcTarget
from jobagent.pipeline import yc_jobs as yc
from jobagent.pipeline.dedupe import dedupe_key
from jobagent.pipeline.normalize import normalize

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "yc"
ROBOTS = "https://www.ycombinator.com/robots.txt"
SPEC = SearchSpec(keywords=[], countries=[])
NOW = datetime(2026, 12, 17, 1, 18, tzinfo=UTC)
FOUNDING, SWEDISH = "123479", "123110"
FOUNDING_PAGE = "https://www.ycombinator.com/companies/revion/jobs/bThXRcL-founding-engineer"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def page_with(slug: str, postings: list[dict[str, Any]] | None = None) -> str:
    """Revion's list page as another company's, optionally with other postings."""
    page = fixture("revion_jobs.html")
    data = json.loads(html.unescape(re.search(r'data-page="([^"]*)"', page).group(1)))  # type: ignore[union-attr]
    if postings is not None:
        data["props"]["jobPostings"] = postings
    for job in data["props"]["jobPostings"]:
        job["url"] = job["url"].replace("/companies/revion/", f"/companies/{slug}/")
    return re.sub(
        r'data-page="[^"]*"', lambda _: f'data-page="{html.escape(json.dumps(data), quote=True)}"', page
    )


def target(
    slug: str, company_id: int, *, board: bool = False, fetched: datetime | None = None, source_id: int = 0
) -> YcTarget:
    company = Company(
        slug=slug,
        name=slug.title(),
        tier=Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[SourceConfig(platform=Platform.YC, tenant=slug)],
    )
    return YcTarget(company, company_id, board, source_id or company_id, fetched)


def list_url(slug: str) -> str:
    return f"https://www.ycombinator.com/companies/{slug}/jobs"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


# --- order ---------------------------------------------------------------------------------------


def test_order_stale_first_then_no_board_then_oldest() -> None:
    hours = lambda n: NOW - timedelta(hours=n)  # noqa: E731
    targets = [
        target("fresh-noboard", 1, fetched=hours(5)),
        target("old-board", 2, board=True, fetched=hours(100)),
        target("old-noboard", 3, fetched=hours(60)),
        target("never-board", 4, board=True),
        target("never-noboard", 5),
        target("older-noboard", 6, fetched=hours(90)),
        target("fresh-board", 7, board=True, fetched=hours(1)),
    ]
    assert [t.company.slug for t in yc.order(targets, NOW)] == [
        "never-noboard",  # not fetched in 48 h, no board, never fetched
        "older-noboard",
        "old-noboard",
        "never-board",  # board companies after every stale no-board one
        "old-board",
        "fresh-noboard",  # fetched within 48 h: last, no board first
        "fresh-board",
    ]


def test_board_companies_are_reached_once_no_board_ones_are_fresh() -> None:
    """The 48 h window is what lets the 43 board companies in: at 240 pages a day the 334 no-board
    companies are all fresh within two days, so a stale board company comes before any of them."""
    targets = [target("noboard", 1, fetched=NOW - timedelta(hours=20)), target("board", 2, board=True)]
    assert [t.company.slug for t in yc.order(targets, NOW)] == ["board", "noboard"]


@respx.mock
async def test_pages_are_read_one_at_a_time_at_least_a_second_apart() -> None:
    """Storing got faster; reading ycombinator.com must not."""
    clock = Clock()
    starts: list[float] = []
    in_flight = 0

    async def sleep(seconds: float) -> None:
        clock.now += seconds

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight
        in_flight += 1
        assert in_flight == 1
        starts.append(clock.now)
        await asyncio.sleep(0)
        clock.now += 0.2  # the site answers faster than the spacing
        in_flight -= 1
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(200, text=page_with(request.url.path.split("/")[2], []))

    respx.get(url__startswith="https://www.ycombinator.com/").mock(side_effect=answer)
    targets = [target(f"co-{i}", i + 1) for i in range(yc.MAX_PAGES_PER_RUN)]
    async with PoliteClient(clock=clock, sleep=sleep) as http:  # the run's own settings: nothing overridden
        fetched = await yc.fetch(targets, SPEC, http, clock=clock)
    assert [r.kind for r in fetched.results] == [yc.OK] * 80
    assert len(starts) == 81
    assert min(b - a for a, b in itertools.pairwise(starts)) >= 0.999


# --- fetch: budget, robots, blocks, 404s -----------------------------------------------------------


@respx.mock
async def test_budget_runs_out_and_the_rest_wait(http: PoliteClient) -> None:
    clock = Clock()

    def page(request: httpx.Request) -> httpx.Response:
        clock.now += 100  # each page takes 100 s
        slug = request.url.path.split("/")[2]
        return httpx.Response(200, text=page_with(slug))

    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=fixture("robots.txt")))
    respx.get(url__regex=r"/companies/[^/]+/jobs$").mock(side_effect=page)
    targets = [target(f"co-{i}", i) for i in range(1, 6)]
    fetched = await yc.fetch(targets, SPEC, http, budget_seconds=250, clock=clock)
    assert [r.kind for r in fetched.results] == [yc.OK, yc.OK, yc.OK, yc.WAITING, yc.WAITING]
    assert fetched.host == yc.HOST_OK
    assert [len(r.raws) for r in fetched.results[:3]] == [2, 2, 2]


@respx.mock
async def test_403_stops_the_host_for_the_run(http: PoliteClient) -> None:
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=fixture("robots.txt")))
    respx.get(list_url("a")).mock(return_value=httpx.Response(200, text=page_with("a")))
    respx.get(list_url("b")).mock(return_value=httpx.Response(403))
    later = respx.get(list_url("c")).mock(return_value=httpx.Response(200, text=page_with("c")))
    fetched = await yc.fetch([target("a", 1), target("b", 2), target("c", 3)], SPEC, http)
    assert [r.kind for r in fetched.results] == [yc.OK, yc.BLOCKED, yc.HOST_STOPPED]
    assert fetched.host == yc.HOST_BLOCKED
    assert later.call_count == 0  # nothing after the block: no workarounds


@respx.mock
async def test_robots_403_stops_everything(http: PoliteClient) -> None:
    respx.get(ROBOTS).mock(return_value=httpx.Response(403))
    page = respx.get(list_url("a")).mock(return_value=httpx.Response(200, text=page_with("a")))
    fetched = await yc.fetch([target("a", 1)], SPEC, http)
    assert fetched.host == yc.HOST_BLOCKED
    assert [r.kind for r in fetched.results] == [yc.HOST_STOPPED]
    assert page.call_count == 0


@respx.mock
async def test_robots_unreachable_fetches_nothing(http: PoliteClient) -> None:
    respx.get(ROBOTS).mock(return_value=httpx.Response(404))
    page = respx.get(list_url("a")).mock(return_value=httpx.Response(200, text=page_with("a")))
    fetched = await yc.fetch([target("a", 1)], SPEC, http)
    assert fetched.host == yc.HOST_FAILED
    assert [r.kind for r in fetched.results] == [yc.WAITING]
    assert page.call_count == 0


@respx.mock
async def test_robots_disallowing_job_pages_is_never_fetched(http: PoliteClient) -> None:
    robots = fixture("robots.txt").replace("Disallow: /companies?*", "Disallow: /companies/*/jobs")
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=robots))
    page = respx.get(list_url("a")).mock(return_value=httpx.Response(200, text=page_with("a")))
    fetched = await yc.fetch([target("a", 1)], SPEC, http)
    assert [r.kind for r in fetched.results] == [yc.DISALLOWED]
    assert fetched.host == yc.HOST_BLOCKED  # counts toward the digest warning
    assert page.call_count == 0


@respx.mock
async def test_404_is_gone_and_5xx_transient(http: PoliteClient) -> None:
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=fixture("robots.txt")))
    respx.get(list_url("gone")).mock(return_value=httpx.Response(404))
    respx.get(list_url("down")).mock(return_value=httpx.Response(503))
    respx.get(list_url("odd")).mock(return_value=httpx.Response(200, text="<html>new layout</html>"))
    fetched = await yc.fetch([target("gone", 1), target("down", 2), target("odd", 3)], SPEC, http)
    assert [r.kind for r in fetched.results] == [yc.GONE, yc.TRANSIENT, yc.TRANSIENT]
    assert fetched.host == yc.HOST_OK
    assert fetched.results[0].error == "FetchError: HTTP 404 from www.ycombinator.com"


# --- job pages ------------------------------------------------------------------------------------


def _routes() -> tuple[respx.Route, respx.Route]:
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=fixture("robots.txt")))
    respx.get(list_url("revion")).mock(return_value=httpx.Response(200, text=fixture("revion_jobs.html")))
    founding = respx.get(FOUNDING_PAGE).mock(
        return_value=httpx.Response(200, text=fixture("revion_job.html"))
    )
    swedish = respx.get(url__regex=r"/jobs/.*swedish").mock(
        return_value=httpx.Response(200, text=fixture("revion_job.html"))
    )
    return founding, swedish


@respx.mock
async def test_job_page_for_a_new_filter_survivor(http: PoliteClient) -> None:
    founding, swedish = _routes()
    fetched = await yc.fetch([target("revion", 1)], SPEC, http, known={1: frozenset()}, board_keys={})
    jobs = {r.source_job_id: r for r in fetched.results[0].raws}
    assert jobs[FOUNDING].has_description
    assert jobs[FOUNDING].description_text.startswith("About Revion")
    assert founding.call_count == 1
    assert swedish.call_count == 0  # "Founding Engineer (Swedish-speaking)": a language I do not speak
    assert fetched.details == 1


@respx.mock
async def test_no_job_page_for_known_jobs_or_board_duplicates(http: PoliteClient) -> None:
    founding, swedish = _routes()
    duplicate = normalize(
        (await _raw_jobs(http))[FOUNDING].model_copy(update={"location_raw": "London, England, GB / Remote"}),
        source="ashby:revion",
    )
    key = dedupe_key(duplicate)
    assert key is not None
    fetched = await yc.fetch(
        [target("revion", 1)],
        SPEC,
        http,
        known={1: frozenset({SWEDISH})},  # stored before: not new
        board_keys={1: frozenset({key})},  # Founding Engineer, GB: on the board
    )
    assert fetched.details == 0
    assert founding.call_count == 0
    assert swedish.call_count == 0
    assert not any(r.has_description for r in fetched.results[0].raws)


@respx.mock
async def test_job_pages_capped_per_run(http: PoliteClient) -> None:
    founding, swedish = _routes()
    fetched = await yc.fetch(
        [target("revion", 1)], SPEC, http, max_details=1, known={1: frozenset()}, board_keys={}
    )
    assert fetched.details == 1
    assert founding.call_count + swedish.call_count == 1


@respx.mock
async def test_dry_run_reads_no_job_pages(http: PoliteClient) -> None:
    founding, swedish = _routes()
    fetched = await yc.fetch([target("revion", 1)], SPEC, http)  # known=None: dry run
    assert fetched.details == 0
    assert founding.call_count + swedish.call_count == 0
    assert len(fetched.results[0].raws) == 2


@respx.mock
async def test_job_page_403_stops_the_host(http: PoliteClient) -> None:
    respx.get(ROBOTS).mock(return_value=httpx.Response(200, text=fixture("robots.txt")))
    respx.get(list_url("revion")).mock(return_value=httpx.Response(200, text=fixture("revion_jobs.html")))
    respx.get(url__regex=r"/companies/revion/jobs/.+").mock(return_value=httpx.Response(403))
    other = respx.get(list_url("next")).mock(return_value=httpx.Response(200, text=page_with("next")))
    fetched = await yc.fetch(
        [target("revion", 1), target("next", 2)], SPEC, http, known={1: frozenset()}, board_keys={}
    )
    first, second = fetched.results
    assert first.kind == yc.OK  # its list page was read: stored
    assert len(first.raws) == 2
    assert second.kind == yc.HOST_STOPPED
    assert fetched.host == yc.HOST_BLOCKED
    assert other.call_count == 0


async def _raw_jobs(http: PoliteClient) -> dict[str, Any]:
    fetched = await yc.fetch([target("revion", 1)], SPEC, http)
    return {r.source_job_id: r for r in fetched.results[0].raws}


def test_report_summary() -> None:
    report = yc.YcReport(total=377, new=3, jobs=40, details=2, merged=1, went_stale=1)
    report.kinds.update({yc.OK: 118, yc.GONE: 1, yc.TRANSIENT: 1})
    assert report.summary() == (
        "yc jobs: fetched 120 of 377 (ok 118, gone 1, transient 1); 40 jobs, 3 new, 2 job pages; "
        "1 merged into board jobs; 1 pages stopped (404 x3); 257 waiting"
    )
    report.host = yc.HOST_BLOCKED
    assert report.summary().endswith("; host blocked")


@pytest.mark.parametrize("skip", ["yc jobs: skipped (--company run)"])
def test_report_skip(skip: str) -> None:
    assert yc.YcReport(skip=skip).summary() == skip
