"""YC job pages against the test database (skipped unless TEST_DATABASE_URL is set): which companies,
the Revion duplicate on real fixtures, filling a known or already-emailed board job, a YC job seen
before the board, the first posted date kept, 3 x 404, the host warning, signals and the dry run
before migration 0014."""

import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from jobagent.adapters.ashby import AshbySource
from jobagent.adapters.yc_jobs import YcJobsSource, page_props
from jobagent.core import models as core
from jobagent.db import board_checks, repo
from jobagent.db import yc_jobs as store
from jobagent.db.ingest_runs import BLOCKED, OK
from jobagent.db.models import Company, Job, Source
from jobagent.digest.select import select_digest
from jobagent.pipeline import crawl as crawl_module
from jobagent.pipeline import yc_jobs as yc
from jobagent.pipeline.crawl import store_listing
from jobagent.pipeline.dedupe import merge_yc_duplicates
from jobagent.pipeline.signals import detect
from tests.adapters.conftest import load_fixture
from tests.db.conftest import needs_db
from tests.db.test_digest_store import HASH, TODAY, rank, seed
from tests.db.test_digest_store import job as digest_job

pytestmark = needs_db

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "yc"
DAY1 = datetime(2026, 12, 16, 1, 18, tzinfo=UTC)
FOUNDING, SWEDISH = "123479", "123110"
ASHBY_ID = "c8caf99b-c916-4754-83d0-0aafb9de62e2"
NEW_YORK = "New York, NY, US"


def yc_items() -> list[dict[str, Any]]:
    page = (FIXTURES / "revion_jobs.html").read_text(encoding="utf-8")
    return copy.deepcopy(page_props(page, "WaasShowJobsPage")["jobPostings"])


def ashby_item(**changes: Any) -> dict[str, Any]:
    return copy.deepcopy(load_fixture("ashby_revion.json")["jobs"][0]) | changes


def add_startup(session: Session, slug: str = "revion", *, hiring: bool | None = True) -> int:
    repo.upsert_yc_company(
        session, registry_slugs=frozenset(), slug=slug, name=slug.title(), yc_batch="W26", is_hiring=hiring
    )
    return session.scalars(select(Company.id).where(Company.slug == slug)).one()


def core_company(slug: str, platform: core.Platform) -> core.Company:
    return core.Company(
        slug=slug,
        name=slug.title(),
        tier=core.Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[core.SourceConfig(platform=platform, tenant=slug)],
    )


def add_board(session: Session, company_id: int, slug: str = "revion") -> int:
    board_checks.save_source(session, company_id, core.Platform.ASHBY, slug)
    return session.scalars(
        select(Source.id).where(Source.company_id == company_id, Source.platform == "ashby")
    ).one()


def store_ashby(session: Session, run_id: int, source_id: int, items: list[dict[str, Any]]) -> set[int]:
    c = core_company("revion", core.Platform.ASHBY)
    raws = [AshbySource(c, c.sources[0], None)._to_raw_job(i) for i in items]  # type: ignore[arg-type]
    stored = store_listing(
        session,
        run_id,
        company=c,
        config=c.sources[0],
        source_id=source_id,
        known=repo.known_job_ids(session, source_id),
        raws=raws,
        full_listing=True,
        error=None,
    )
    return set(stored.new_job_ids)


def yc_target(session: Session, company_id: int, slug: str = "revion") -> store.YcTarget:
    found, _ = store.targets(session, frozenset())
    chosen = [t for t in found if t.company_id == company_id]
    return store.ensure_sources(session, chosen)[0]


def store_yc(
    session: Session, run_id: int, target: store.YcTarget, items: list[dict[str, Any]], now: datetime = DAY1
) -> set[int]:
    src = YcJobsSource(target.company, target.company.sources[0], None, now=lambda: now)  # type: ignore[arg-type]
    raws = [src._to_raw_job(i, now) for i in items]
    fetched = yc.YcFetch([yc.YcFetched(target, yc.OK, raws)], yc.HOST_OK)
    return set(yc.store_all(session, run_id, fetched, now, yc.YcReport()).new_job_ids)


def job_row(session: Session, source_job_id: str) -> Job:
    return session.scalars(select(Job).where(Job.source_job_id == source_job_id)).one()


def emailed(session: Session, run_id: int, job_ids: list[int]) -> None:
    repo.begin_digest(session, run_id, job_ids, "<id@test>")
    repo.mark_digest_sent(session, run_id, "gmail-id")


# --- which companies ------------------------------------------------------------------------------


def test_targets_hiring_confirmed_startups_outside_the_registry(session: Session) -> None:
    hiring = add_startup(session, "hiring")
    add_startup(session, "not-hiring", hiring=False)
    add_startup(session, "unknown", hiring=None)
    add_startup(session, "in-yaml")
    with_board = add_startup(session, "boarded")
    add_board(session, with_board, "boarded")
    stopped = add_startup(session, "stopped")
    found, bad = store.targets(session, frozenset({"in-yaml"}))
    assert bad == 0
    assert {t.company.slug: t.has_board for t in found} == {
        "hiring": False,
        "boarded": True,
        "stopped": False,
    }
    target = store.ensure_sources(session, [t for t in found if t.company_id == stopped])[0]
    assert target.source_id is not None
    session.execute(update(Source).where(Source.id == target.source_id).values(status="stale"))
    assert "stopped" not in {t.company.slug for t in store.targets(session, frozenset())[0]}
    assert hiring in {t.company_id for t in found}


def test_ensure_sources_is_idempotent_and_hidden_from_board_detection(session: Session) -> None:
    company_id = add_startup(session)
    session.execute(update(Company).where(Company.id == company_id).values(website="https://revion.inc"))
    first = yc_target(session, company_id)
    again = store.ensure_sources(session, [first])[0]
    assert first.source_id == again.source_id
    row = session.get_one(Source, first.source_id)
    assert (row.kind, row.platform, row.tenant) == ("yc", "yc", "revion")
    # a YC jobs page is not a board: the company still goes to board detection
    assert company_id in {c.company_id for c in board_checks.candidates(session, DAY1, frozenset())}


# --- the Revion duplicate, on the live fixtures ---------------------------------------------------


def test_real_revion_fixtures_stay_three_jobs(session: Session) -> None:
    """YC's Founding Engineer is London / Remote (GBP); Ashby's is New York (USD): different openings."""
    company_id = add_startup(session)
    run = repo.start_run(session)
    store_ashby(session, run, add_board(session, company_id), [ashby_item()])
    store_yc(session, run, yc_target(session, company_id), yc_items())
    report = merge_yc_duplicates(session, run)
    assert report.merged == 0
    jobs = session.scalars(select(Job).where(Job.company_id == company_id, Job.status == "active")).all()
    assert len(jobs) == 3
    salaries = {j.source_job_id: (j.salary_min, j.salary_max, j.salary_currency) for j in jobs}
    assert salaries[ASHBY_ID] == (150_000, 275_000, "USD")  # no salary crossing
    assert salaries[FOUNDING] == (90_000, 150_000, "GBP")
    assert salaries[SWEDISH] == (90_000, 150_000, "GBP")
    assert job_row(session, FOUNDING).url.startswith("https://www.ycombinator.com/companies/revion/jobs/")


def test_moved_to_new_york_the_yc_job_merges_into_the_ashby_record(session: Session) -> None:
    company_id = add_startup(session)
    run = repo.start_run(session)
    no_years = ashby_item(descriptionPlain="Build things.", descriptionHtml="<p>Build things.</p>")
    store_ashby(session, run, add_board(session, company_id), [no_years])
    items = yc_items()
    items[0] |= {"location": NEW_YORK, "minExperience": "3+ years"}
    store_yc(session, run, yc_target(session, company_id), items)
    report = merge_yc_duplicates(session, run)
    assert report.merged == 1
    active = session.scalars(select(Job).where(Job.company_id == company_id, Job.status == "active")).all()
    assert sorted(j.source_job_id for j in active) == sorted([ASHBY_ID, SWEDISH])  # one Founding Engineer
    board, merged = job_row(session, ASHBY_ID), job_row(session, FOUNDING)
    assert merged.merged_into_id == board.id
    assert merged.status == "stale"
    assert board.url.startswith("https://jobs.ashbyhq.com/")  # the Ashby apply link
    assert (board.salary_min, board.salary_max, board.salary_currency) == (150_000, 275_000, "USD")  # kept
    assert board.visa_text == "US citizenship/visa not required"  # filled: Ashby has none
    assert board.min_yoe == 3  # filled: Ashby's posting states none


def test_salary_filled_only_when_the_board_has_none(session: Session) -> None:
    company_id = add_startup(session)
    run = repo.start_run(session)
    store_ashby(session, run, add_board(session, company_id), [ashby_item(compensation=None)])
    items = yc_items()
    items[0] |= {"location": NEW_YORK, "salaryRange": "$140K - $180K"}
    store_yc(session, run, yc_target(session, company_id), items)
    merge_yc_duplicates(session, run)
    board = job_row(session, ASHBY_ID)
    assert (board.salary_min, board.salary_max, board.salary_currency) == (140_000, 180_000, "USD")


def test_known_and_emailed_board_job_filled_but_never_new_or_resent(session: Session) -> None:
    company_id = add_startup(session)
    board_source = add_board(session, company_id)
    run1 = repo.start_run(session)
    store_ashby(session, run1, board_source, [ashby_item(compensation=None)])
    board_id = job_row(session, ASHBY_ID).id
    emailed(session, run1, [board_id])

    run2 = repo.start_run(session)
    assert store_ashby(session, run2, board_source, [ashby_item(compensation=None)]) == set()  # known
    items = yc_items()
    items[0] |= {"location": NEW_YORK}
    yc_new = store_yc(session, run2, yc_target(session, company_id), items)
    report = merge_yc_duplicates(session, run2)
    board = job_row(session, ASHBY_ID)
    assert board.salary_currency == "GBP"  # filled (Ashby shows no pay)
    assert board.first_seen_run_id == run1  # still the board's first sight: not new
    yc_row = job_row(session, FOUNDING)
    assert yc_row.id in yc_new  # stored this run ...
    assert yc_row.id in report.not_new  # ... but it is the board's job, never a new one
    assert board_id not in report.not_new  # nothing to take back: the board job was not new
    assert board_id in repo.held_job_ids(session)  # still emailed: never sent again


def test_yc_job_seen_before_the_board_job(session: Session) -> None:
    """The board is found later: the board record wins, takes the YC row's first sight (not new), and
    an emailed YC job keeps the board job from being emailed again."""
    company_id = add_startup(session)
    run1 = repo.start_run(session)
    items = yc_items()
    items[0] |= {"location": NEW_YORK}
    store_yc(session, run1, yc_target(session, company_id), items)
    yc_id = job_row(session, FOUNDING).id
    assert job_row(session, FOUNDING).url.startswith("https://www.ycombinator.com/")  # YC-only: YC page
    emailed(session, run1, [yc_id])

    run2 = repo.start_run(session)
    new = store_ashby(session, run2, add_board(session, company_id), [ashby_item()])
    board_id = job_row(session, ASHBY_ID).id
    assert board_id in new  # the upsert saw it for the first time ...
    report = merge_yc_duplicates(session, run2)
    assert board_id in report.not_new  # ... but it is the YC job we already had
    assert ("ashby:revion", ASHBY_ID) in report.not_new_keys
    board = job_row(session, ASHBY_ID)
    assert board.first_seen_run_id == run1
    assert job_row(session, FOUNDING).merged_into_id == board_id
    assert board_id in repo.held_job_ids(session)


def test_merge_is_repeated_every_run_without_new_effects(session: Session) -> None:
    company_id = add_startup(session)
    run = repo.start_run(session)
    store_ashby(session, run, add_board(session, company_id), [ashby_item(compensation=None)])
    items = yc_items()
    items[0] |= {"location": NEW_YORK}
    target = yc_target(session, company_id)
    store_yc(session, run, target, items)
    merge_yc_duplicates(session, run)
    run2 = repo.start_run(session)
    store_yc(session, run2, target, items)  # the upsert makes the YC row active again ...
    report = merge_yc_duplicates(session, run2)
    assert job_row(session, FOUNDING).status == "stale"  # ... and the merge closes it again
    assert report.merged == 1
    assert report.not_new == set()  # first seen in run 1: nothing new either way


# --- posted date, 404s, hiring changes ------------------------------------------------------------


def test_posted_at_is_set_on_first_sight_only(session: Session) -> None:
    company_id = add_startup(session)
    target = yc_target(session, company_id)
    store_yc(session, repo.start_run(session), target, yc_items(), now=DAY1)  # "28 days"
    first = job_row(session, FOUNDING).posted_at
    assert first == datetime(2026, 11, 18, tzinfo=UTC)
    later = yc_items()
    later[0]["createdAt"] = "29 days"  # a day later
    store_yc(session, repo.start_run(session), target, later, now=DAY1 + timedelta(days=1))
    assert job_row(session, FOUNDING).posted_at == first
    rounded = yc_items()
    rounded[0]["createdAt"] = "about 1 month"  # YC rounds differently later: still the first date
    store_yc(session, repo.start_run(session), target, rounded, now=DAY1 + timedelta(days=3))
    assert job_row(session, FOUNDING).posted_at == first


def test_three_404s_stop_the_page_until_hiring_changes(session: Session) -> None:
    company_id = add_startup(session)
    target = yc_target(session, company_id)
    store_yc(session, repo.start_run(session), target, yc_items())
    gone = yc.YcFetch([yc.YcFetched(target, yc.GONE, error="FetchError: HTTP 404")], yc.HOST_OK)
    for n in range(1, 4):
        report = yc.YcReport()
        yc.store_all(session, repo.start_run(session), gone, DAY1 + timedelta(days=n), report)
        assert report.went_stale == (n == 3)
    assert session.get_one(Source, target.source_id).status == "stale"
    assert job_row(session, FOUNDING).status == "stale"  # its jobs close
    assert company_id not in {t.company_id for t in store.targets(session, frozenset())[0]}
    # the YC directory says hiring stopped, then started again: the page is fetched again
    for hiring in (False, True):
        repo.upsert_yc_company(
            session,
            registry_slugs=frozenset(),
            slug="revion",
            name="Revion",
            yc_batch="W26",
            is_hiring=hiring,
        )
    assert session.get_one(Source, target.source_id).status == "active"
    assert company_id in {t.company_id for t in store.targets(session, frozenset())[0]}


def test_a_good_fetch_resets_the_404_count(session: Session) -> None:
    company_id = add_startup(session)
    target = yc_target(session, company_id)
    gone = yc.YcFetch([yc.YcFetched(target, yc.GONE, error="404")], yc.HOST_OK)
    for _ in range(2):
        yc.store_all(session, repo.start_run(session), gone, DAY1, yc.YcReport())
    store_yc(session, repo.start_run(session), target, yc_items())
    assert session.get_one(Source, target.source_id).failed_runs == 0


# --- the host warning -----------------------------------------------------------------------------


def test_host_warning_after_three_blocked_runs_in_a_row(session: Session) -> None:
    for status in (BLOCKED, BLOCKED):
        store.record_host(session, status, {})
    assert store.host_warning(session) is None
    store.record_host(session, BLOCKED, {})
    warning = store.host_warning(session)
    assert warning is not None
    assert "last 3 runs" in warning
    store.record_host(session, OK, {})  # reachable again: no warning
    assert store.host_warning(session) is None


def test_store_all_records_the_host(session: Session) -> None:
    company_id = add_startup(session)
    target = yc_target(session, company_id)
    blocked = yc.YcFetch([yc.YcFetched(target, yc.BLOCKED, error="BlockedError: HTTP 403")], yc.HOST_BLOCKED)
    for _ in range(3):
        yc.store_all(session, repo.start_run(session), blocked, DAY1, yc.YcReport())
    assert store.blocked_runs_in_a_row(session) == 3
    assert session.get_one(Source, target.source_id).status == "active"  # retried next run


def test_digest_carries_the_warning_and_the_salary(session: Session) -> None:
    ids = seed(session, {"acme": [digest_job("acme", "1")]})
    rank(session, ids[("acme", "1")], 88, "High")
    session.execute(
        update(Job)
        .where(Job.id == ids[("acme", "1")])
        .values(salary_min=150_000, salary_max=275_000, salary_currency="USD")
    )
    digest = select_digest(session, HASH, TODAY)
    assert digest is not None
    assert digest.warnings == ()
    assert digest.sections[0].lines[0].pay == "$150K\u2013$275K"  # no pay text: the structured salary
    for _ in range(3):
        store.record_host(session, BLOCKED, {})
    digest = select_digest(session, HASH, TODAY)
    assert digest is not None
    assert len(digest.warnings) == 1
    assert digest.warnings[0].startswith("YC job pages: ycombinator.com has blocked the last 3 runs")


# --- signals and the dry run ----------------------------------------------------------------------


def test_signals_ignore_merged_yc_rows(session: Session) -> None:
    company_id = add_startup(session)
    earlier = repo.start_run(session)  # both sources were first crawled before: their jobs can be new
    run = repo.start_run(session)
    board_source = add_board(session, company_id)
    session.execute(update(Source).where(Source.id == board_source).values(first_crawl_run_id=earlier))
    store_ashby(session, run, board_source, [ashby_item()])
    items = yc_items()[:1]
    items[0] |= {"location": NEW_YORK}
    target = yc_target(session, company_id)
    session.execute(update(Source).where(Source.id == target.source_id).values(first_crawl_run_id=earlier))
    store_yc(session, run, target, items)
    merge_yc_duplicates(session, run)
    report = detect(session, datetime.now(UTC))
    assert report.added["new_role"] == 1  # the Ashby job only, not its YC duplicate


def test_run_plan_caps_in_rotation_order_and_creates_sources_for_those_only(session: Session) -> None:
    from jobagent.jobs.run import YcJobsStep, _yc_jobs_plan

    boarded = add_startup(session, "boarded")
    add_board(session, boarded, "boarded")
    run = repo.start_run(session)
    store_ashby_for = core_company("boarded", core.Platform.ASHBY)
    raws = [AshbySource(store_ashby_for, store_ashby_for.sources[0], None)._to_raw_job(ashby_item())]  # type: ignore[arg-type]
    board_source = session.scalars(
        select(Source.id).where(Source.company_id == boarded, Source.platform == "ashby")
    ).one()
    store_listing(
        session,
        run,
        company=store_ashby_for,
        config=store_ashby_for.sources[0],
        source_id=board_source,
        known=frozenset(),
        raws=raws,
        full_listing=True,
        error=None,
    )
    plain = [add_startup(session, slug) for slug in ("one", "two")]
    plan, note = _yc_jobs_plan(session, YcJobsStep(frozenset(), limit=2))
    assert note is None
    assert plan is not None
    assert [t.company.slug for t in plan.targets] == ["one", "two"]  # no board first; the cap is 2
    assert plan.report.total == 3
    assert all(t.source_id for t in plan.targets)
    yc_sources = session.scalars(select(Source.company_id).where(Source.platform == "yc")).all()
    assert sorted(yc_sources) == sorted(plain)  # the board company was not reached: no row for it
    plan, _ = _yc_jobs_plan(session, YcJobsStep(frozenset(), limit=3))
    assert plan is not None
    assert plan.board_keys[boarded] == {("boarded", "founding engineer", "US")}


def test_reactivated_yc_row_of_an_emailed_board_job_is_never_emailed(session: Session) -> None:
    """Board job emailed -> YC duplicate merged into it -> the board job goes -> YC still lists the
    role, so its row is active again: still the same role, never in a digest."""
    company_id = add_startup(session)
    board_source = add_board(session, company_id)
    run1 = repo.start_run(session)
    store_ashby(session, run1, board_source, [ashby_item()])
    board_id = job_row(session, ASHBY_ID).id
    emailed(session, run1, [board_id])

    items = yc_items()[:1]
    items[0] |= {"location": NEW_YORK}
    target = yc_target(session, company_id)
    run2 = repo.start_run(session)
    store_yc(session, run2, target, items)
    merge_yc_duplicates(session, run2)
    yc_id = job_row(session, FOUNDING).id
    assert job_row(session, FOUNDING).merged_into_id == board_id

    session.execute(update(Job).where(Job.id == board_id).values(status="stale"))  # the board job goes
    run3 = repo.start_run(session)
    store_yc(session, run3, target, items)  # YC still lists it
    merge_yc_duplicates(session, run3)  # no active board job to merge into
    yc_row = job_row(session, FOUNDING)
    assert yc_row.status == "active"  # live again ...
    assert yc_row.merged_into_id == board_id  # ... still linked
    rank(session, yc_id, 90, "High")  # it would qualify on its own
    assert yc_id in repo.held_job_ids(session)
    digest = select_digest(session, HASH, TODAY)
    assert digest is None or yc_id not in digest.job_ids
    # control: without the link the same row would go out, so the link is what holds it back
    session.execute(update(Job).where(Job.id == yc_id).values(merged_into_id=None))
    digest = select_digest(session, HASH, TODAY)
    assert digest is not None
    assert yc_id in digest.job_ids


def test_directory_warning_after_three_runs_blocked(session: Session) -> None:
    from jobagent.db import ingest_runs
    from jobagent.db.models import IngestRun, Run

    blocked_at = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)

    def run_at(when: datetime) -> None:
        run_id = repo.start_run(session)
        session.execute(update(Run).where(Run.id == run_id).values(started_at=when))

    run_at(blocked_at - timedelta(hours=12))  # before the block: not counted
    ingest = ingest_runs.start(session, store.DIRECTORY_NAME)
    ingest_runs.finish(session, ingest, BLOCKED, {}, "DirectoryBlockedError: HTTP 403")
    session.execute(update(IngestRun).where(IngestRun.id == ingest).values(started_at=blocked_at))
    run_at(blocked_at + timedelta(minutes=1))  # the run that hit the block
    run_at(blocked_at + timedelta(hours=12))
    assert store.directory_runs_blocked(session) == 2
    assert store.warnings(session) == ()
    run_at(blocked_at + timedelta(hours=24))  # third run in a row: still blocked (skipped each time)
    warnings = store.warnings(session)
    assert len(warnings) == 1
    assert warnings[0].startswith("YC directory: blocked for the last 3 runs")
    assert "python -m jobagent.jobs.yc --unblock" in warnings[0]
    for _ in range(3):  # the job pages blocked too: both, the directory first
        store.record_host(session, BLOCKED, {})
    assert [w.split(":")[0] for w in store.warnings(session)] == ["YC directory", "YC job pages"]
    ingest_runs.unblock(session, store.DIRECTORY_NAME)  # I checked the site
    marker = session.scalars(select(IngestRun).order_by(IngestRun.id.desc()).limit(1)).one()
    marker.started_at = blocked_at + timedelta(days=2)
    session.flush()
    assert store.directory_runs_blocked(session) == 0
    assert [w.split(":")[0] for w in store.warnings(session)] == ["YC job pages"]


# --- stored in groups -----------------------------------------------------------------------------


def many_pages(session: Session, count: int) -> yc.YcFetch:
    """`count` companies: every fifth a timeout, the rest one role each."""
    for i in range(count):
        add_startup(session, f"co-{i}")
    found, _ = store.targets(session, frozenset())
    results = []
    for n, t in enumerate(store.ensure_sources(session, sorted(found, key=lambda t: t.company_id))):
        if n % 5 == 0:
            results.append(yc.YcFetched(t, yc.TRANSIENT, error="TimeoutError: source took too long"))
            continue
        src = YcJobsSource(t.company, t.company.sources[0], None, now=lambda: DAY1)  # type: ignore[arg-type]
        results.append(yc.YcFetched(t, yc.OK, [src._to_raw_job(yc_items()[0], DAY1)]))
    return yc.YcFetch(results, yc.HOST_OK)


def test_storing_50_companies_takes_a_few_statements(session: Session) -> None:
    fetched = many_pages(session, 50)
    run_id = repo.start_run(session)
    session.commit()
    statements: list[str] = []

    def count(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", count)
    report = yc.YcReport(total=50)
    try:
        stored = yc.store_all(session, run_id, fetched, DAY1, report)
    finally:
        event.remove(connection, "before_cursor_execute", count)
    letters = sum("INSERT INTO dead_letter" in s for s in statements)
    assert letters == 10
    assert len(statements) - letters <= 25  # one company at a time took about 11 each
    assert (len(stored.new_job_ids), report.jobs, report.new, report.fetched) == (40, 40, 40, 50)
    assert "one by one" not in report.summary()


def test_a_failed_group_is_counted_once_and_said_in_the_summary(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched = many_pages(session, 10)
    run_id = repo.start_run(session)
    session.commit()

    def fail(*_: Any) -> Any:
        raise RuntimeError

    monkeypatch.setattr(crawl_module, "_store_together", fail)
    report = yc.YcReport(total=10)
    stored = yc.store_all(session, run_id, fetched, DAY1, report)
    assert (len(stored.new_job_ids), report.jobs, report.new, report.fetched) == (8, 8, 8, 10)
    assert report.summary().endswith("; 1 groups stored one by one")
