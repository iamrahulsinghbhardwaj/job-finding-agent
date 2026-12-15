"""The startup board crawl without a database: classification, the other-company check, per-host
workers, the run budget, a block stopping its host, the report and the rank order."""

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import HttpUrl

from jobagent.core.contracts import JobSource, QueryLedger
from jobagent.core.http import BlockedError, FetchError, PoliteClient, TransientError
from jobagent.core.models import Company, Platform, RawJob, SearchSpec, SourceConfig, Tier
from jobagent.db.startup_boards import StartupBoard
from jobagent.pipeline import startup_boards as sb
from jobagent.pipeline.crawl import _Plan, fetch_startup_boards, preview_startup_boards
from jobagent.pipeline.normalize import normalize
from jobagent.pipeline.rank import rank_priority
from tests.fakes import FakeSource

SPEC = SearchSpec(keywords=[], countries=[])


def company(
    slug: str, *boards: tuple[str, str], name: str | None = None, tier: str = "T1_STARTUP"
) -> Company:
    return Company.model_validate(
        {
            "slug": slug,
            "name": name or slug.title(),
            "tier": tier,
            "india_presence": False,
            "europe_presence": False,
            "us_transfer_path": False,
            "sources": [{"platform": p, "tenant": t} for p, t in boards or (("ashby", slug),)],
        }
    )


def raw(slug: str, job_id: str = "1", location: str = "New York City", **extra: Any) -> RawJob:
    return RawJob(
        source_job_id=job_id,
        company_slug=slug,
        title="Founding Engineer",
        location_raw=location,
        url=HttpUrl(f"https://jobs.example/{slug}/{job_id}"),
        posted_at=datetime(2026, 12, 1, tzinfo=UTC),
        raw=extra,
    )


def plan(c: Company, source_id: int, index: int = 0) -> _Plan:
    return _Plan(c, c.sources[index], source_id, frozenset(), QueryLedger())


class Builder:
    """build_source stand-in: a FakeSource (or an error) per tenant; records the order of builds."""

    def __init__(self, sources: dict[str, JobSource | BaseException]) -> None:
        self.sources = sources
        self.built: list[str] = []

    def __call__(self, company: Company, config: SourceConfig, http: PoliteClient) -> JobSource:
        self.built.append(config.tenant)
        source = self.sources[config.tenant]
        if isinstance(source, BaseException):
            return FakeSource([], fail_after=0, error=source)
        return source


class Clock:
    """Fake monotonic clock: each read moves time on by `step` seconds."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


# --- classify and other_company --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (BlockedError("x", host="api.ashbyhq.com", status=403), sb.BLOCKED),
        (FetchError("x", host="api.ashbyhq.com", status=404), sb.GONE),
        (FetchError("x", host="api.lever.co", status=410), sb.GONE),
        (FetchError("x", host="api.lever.co", status=400), sb.TRANSIENT),
        (TransientError("x", host="api.lever.co", status=503), sb.TRANSIENT),
        (TimeoutError(), sb.TRANSIENT),
        (ValueError("bad json"), sb.TRANSIENT),
    ],
)
def test_classify(exc: BaseException, kind: str) -> None:
    assert sb.classify(exc) == kind


def test_other_company_only_for_greenhouse_names() -> None:
    acme = company("acme", ("greenhouse", "acmehq"), name="Acme")
    assert not sb.other_company(Platform.GREENHOUSE, [raw("acme", company_name="Acme, Inc.")], acme, "acmehq")
    assert not sb.other_company(Platform.GREENHOUSE, [raw("acme", company_name="AcmeHQ")], acme, "acmehq")
    assert sb.other_company(Platform.GREENHOUSE, [raw("acme", company_name="Globex")], acme, "acmehq")
    assert not sb.other_company(Platform.GREENHOUSE, [raw("acme")], acme, "acmehq")  # no name: no evidence
    assert not sb.other_company(Platform.GREENHOUSE, [], acme, "acmehq")  # empty board
    assert not sb.other_company(Platform.ASHBY, [raw("acme", company_name="Globex")], acme, "acmehq")


# --- fetch: per-host workers, budget, a block stops its host ----------------------------------------


async def test_every_board_fetched_in_plan_order_with_kinds() -> None:
    a, b, g, lever = (
        company("a"),
        company("b"),
        company("g", ("greenhouse", "g")),
        company("l", ("lever", "l")),
    )
    builder = Builder(
        {
            "a": FakeSource([raw("a")]),
            "b": FetchError("gone", host="api.ashbyhq.com", status=404),
            "g": FakeSource([]),
            "l": TransientError("slow", host="api.lever.co", status=503),
        }
    )
    plans = [plan(a, 1), plan(b, 2), plan(g, 3), plan(lever, 4)]
    async with PoliteClient(min_delay=0) as http:
        fetched = await fetch_startup_boards(plans, SPEC, http, builder, budget_seconds=60)
    assert [(p.source_id, kind) for p, kind, _ in fetched] == [
        (1, sb.OK),
        (2, sb.GONE),
        (3, sb.OK),
        (4, sb.TRANSIENT),
    ]
    ok = fetched[0][2]
    assert ok is not None
    assert [j.source_job_id for j in ok.raws] == ["1"]
    assert ok.full_listing
    gone = fetched[1][2]
    assert gone is not None
    assert gone.error is not None
    assert not gone.full_listing


async def test_a_block_stops_its_host_but_not_the_others() -> None:
    a, b, c, g = company("a"), company("b"), company("c"), company("g", ("greenhouse", "g"))
    builder = Builder(
        {
            "a": BlockedError("403", host="api.ashbyhq.com", status=403),
            "b": FakeSource([raw("b")]),
            "c": FakeSource([raw("c")]),
            "g": FakeSource([raw("g")]),
        }
    )
    plans = [plan(a, 1), plan(b, 2), plan(c, 3), plan(g, 4)]
    async with PoliteClient(min_delay=0) as http:
        fetched = await fetch_startup_boards(plans, SPEC, http, builder, budget_seconds=60)
    assert [kind for _, kind, _ in fetched] == [sb.BLOCKED, sb.HOST_STOPPED, sb.HOST_STOPPED, sb.OK]
    assert sorted(builder.built) == ["a", "g"]  # b and c never built: no request made


async def test_boards_past_the_budget_wait() -> None:
    plans = [plan(company(s), i) for i, s in enumerate(("a", "b", "c"), start=1)]
    builder = Builder({s: FakeSource([raw(s)]) for s in ("a", "b", "c")})
    clock = Clock(step=40.0)  # deadline at 100; reads: start 0, a 40, b 80, c 120
    async with PoliteClient(min_delay=0) as http:
        fetched = await fetch_startup_boards(plans, SPEC, http, builder, budget_seconds=100, clock=clock)
    assert [kind for _, kind, _ in fetched] == [sb.OK, sb.OK, sb.WAITING]
    assert fetched[2][2] is None
    assert builder.built == ["a", "b"]


async def test_greenhouse_board_of_another_company_stores_nothing() -> None:
    g = company("acme", ("greenhouse", "acme"), name="Acme")
    builder = Builder({"acme": FakeSource([raw("acme", company_name="Globex")])})
    async with PoliteClient(min_delay=0) as http:
        fetched = await fetch_startup_boards([plan(g, 1)], SPEC, http, builder, budget_seconds=60)
    (_, kind, result) = fetched[0]
    assert kind == sb.MISMATCH
    assert result is not None
    assert result.raws == []
    assert result.error


async def test_preview_reads_no_stored_state() -> None:
    a = company("a")
    source = FakeSource([raw("a")])
    async with PoliteClient(min_delay=0) as http:
        fetched = await preview_startup_boards(
            [StartupBoard(a, a.sources[0], 7)], SPEC, http, Builder({"a": source})
        )
    assert [(p.source_id, kind) for p, kind, _ in fetched] == [(7, sb.OK)]
    assert source.known_seen == [frozenset()]


# --- report and take ---------------------------------------------------------------------------------


def test_report_summary_counts_only() -> None:
    report = sb.StartupReport(total=200)
    report.kinds.update({sb.OK: 140, sb.GONE: 3, sb.BLOCKED: 1, sb.WAITING: 6})
    report.empty, report.jobs, report.went_stale = 20, 900, 1
    assert report.crawled == 144
    assert report.waiting == 56
    assert report.summary() == (
        "startup boards: crawled 144 of 200 (ok 140 (20 empty), gone 3, blocked 1); 900 jobs; "
        "1 went stale; 56 waiting"
    )


def test_take_caps_in_order() -> None:
    boards = [StartupBoard(company(s), company(s).sources[0], i) for i, s in enumerate("abc")]
    assert [b.source_id for b in sb.take(boards, 2)] == [0, 1]
    assert sb.take(boards, 0) == []
    assert sb.MAX_BOARDS_PER_RUN == 150
    assert sb.RUN_BUDGET == 300.0


# --- rank order --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "location", "priority"),
    [
        ("T1", "San Francisco, CA", 0),
        ("OTHER", "Bengaluru, India", 0),
        ("T1_STARTUP", "Bengaluru, India", 1),
        ("T1_STARTUP", "London, UK", 1),
        ("T1_STARTUP", "Remote - India", 1),
        ("T1_STARTUP", "New York City", 2),
        ("T1_STARTUP", "Remote", 1),  # bare remote: no country, under Can apply in the digest
        ("T1_STARTUP", "Moonbase Alpha", 1),  # no country the parser knows: Can apply ("Location unclear")
        ("T1_STARTUP", "Singapore", 2),
    ],
)
def test_rank_priority(tier: str, location: str, priority: int) -> None:
    c = company("acme", tier=tier)
    job = normalize(raw("acme", location=location), source="ashby:acme")
    assert rank_priority(job, c) == priority
    assert Tier(tier) is c.tier
