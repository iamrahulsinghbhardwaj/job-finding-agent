"""Storing sources together gives exactly what storing them one by one gives (skipped unless
TEST_DATABASE_URL is set): new, known, missing, empty, partly read, first-crawled and failing sources."""

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import HttpUrl
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.db import board_checks, repo
from jobagent.db.models import Company, DeadLetter, Job, Source
from jobagent.pipeline import crawl as crawl_module
from jobagent.pipeline.crawl import GroupStored, Listing, in_groups, listing, store_group
from tests.db.conftest import needs_db

pytestmark = needs_db

NOW = datetime(2026, 12, 26, 1, 17, tzinfo=UTC)
Pages = dict[str, tuple[list[core.RawJob], str | None]]  # slug -> jobs read, error


def raw(slug: str, job_id: str, title: str = "Backend Engineer", **fields: Any) -> core.RawJob:
    values: dict[str, Any] = {
        "source_job_id": job_id,
        "company_slug": slug,
        "title": title,
        "location_raw": "London, UK",
        "url": HttpUrl(f"https://example.com/{slug}/{job_id}"),
        "posted_at": NOW - timedelta(days=3),
        "raw": {"id": job_id},
        "description_text": "Python. 3+ years.",
        "has_description": True,
    }
    return core.RawJob(**(values | fields))


def add_company(session: Session, slug: str, platform: core.Platform) -> tuple[core.Company, int]:
    repo.upsert_yc_company(session, registry_slugs=frozenset(), slug=slug, name=slug.title())
    company_id = session.scalars(select(Company.id).where(Company.slug == slug)).one()
    board_checks.save_source(session, company_id, platform, slug)
    source_id = session.scalars(select(Source.id).where(Source.company_id == company_id)).one()
    company = core.Company(
        slug=slug,
        name=slug.title(),
        tier=core.Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[core.SourceConfig(platform=platform, tenant=slug)],
    )
    return company, source_id


def listings_for(
    session: Session, sources: dict[str, tuple[core.Company, int]], pages: Pages
) -> list[Listing]:
    out = []
    for slug, (raws, error) in pages.items():
        company, source_id = sources[slug]
        out.append(
            listing(
                company=company,
                config=company.sources[0],
                source_id=source_id,
                known=repo.known_job_ids(session, source_id),
                raws=raws,
                full_listing=error is None,
                error=error,
            )
        )
    return out


def snapshot(session: Session, run_ids: list[int]) -> dict[str, Any]:
    """Every stored value except ids of new rows and wall-clock times; runs by their order."""
    session.expire_all()
    order = {run_id: n for n, run_id in enumerate(run_ids)}
    skip = {"id", "company_id", "source_id", "first_seen", "last_seen", "merged_into_id"}
    jobs = {}
    for job, tenant in session.execute(select(Job, Source.tenant).join(Source)):
        row = {c.name: getattr(job, c.name) for c in Job.__table__.columns if c.name not in skip}
        row["first_seen_run_id"] = order[job.first_seen_run_id or -1]
        row["last_seen_run_id"] = order[job.last_seen_run_id or -1]
        jobs[tenant, job.source_job_id] = row
    sources = {
        s.tenant: (
            s.status,
            s.failed_runs,
            s.last_crawled_at,
            s.raw_sample,
            order.get(s.first_crawl_run_id or -1),
        )
        for s in session.scalars(select(Source))
    }
    letters = session.execute(
        select(Source.tenant, DeadLetter.run_id, DeadLetter.error).join(Source).order_by(DeadLetter.id)
    )
    return {"jobs": jobs, "sources": sources, "letters": [(t, order[r], e) for t, r, e in letters]}


def results(session: Session, done: GroupStored) -> list[Any]:
    """What the caller gets back, with job ids turned into the sources' own ids."""
    names = {i: s for i, s in session.execute(select(Job.id, Job.source_job_id))}
    return [
        (
            s.outcome.source,
            s.outcome.counts(),
            s.outcome.complete,
            sorted(names[i] for i in s.new_job_ids),
            [(c.job.source_job_id, c.is_new) for c in s.jobs],
        )
        for s in done.stored
    ]


def pages_by_run(platform: core.Platform) -> list[Pages]:
    no_text = {"description_text": "", "has_description": False}
    later: dict[str, Any] = {"posted_at": NOW + timedelta(days=1)}
    first: Pages = {
        "alpha": ([raw("alpha", "1"), raw("alpha", "2"), raw("alpha", "2", "Copy"), raw("alpha", "3")], None),
        "beta": ([raw("beta", "1", **no_text)], None),
        "empty": ([], None),
        "partly": ([raw("partly", "1")], "TransientError: HTTP 500 from host"),
        "down": ([], "TimeoutError: source took too long"),
    }
    second: Pages = {
        "alpha": ([raw("alpha", "2", "New title", **later), raw("alpha", "4")], None),  # 1 and 3 missing
        "beta": ([raw("beta", "1", **no_text, **later), raw("beta", "2")], None),
        "empty": ([raw("empty", "1")], None),
        "partly": ([raw("partly", "2")], "TransientError: HTTP 500 from host"),  # 1 not counted missed
        "down": ([raw("down", "1")], None),
    }
    third: Pages = {
        "alpha": ([raw("alpha", "1"), raw("alpha", "4")], None),  # 1 is back: known, never new
        "beta": ([], None),  # an empty listing marks nothing missed
        "empty": ([raw("empty", "1")], None),
        "partly": ([raw("partly", "1"), raw("partly", "2")], None),
        "down": ([], "TimeoutError: source took too long"),
    }
    return [first, second, third]


@pytest.mark.parametrize("platform", [core.Platform.ASHBY, core.Platform.YC])
def test_together_equals_one_by_one_over_three_runs(
    session: Session, monkeypatch: pytest.MonkeyPatch, platform: core.Platform
) -> None:
    together = crawl_module._store_together

    def fail(*_: Any) -> Any:
        raise RuntimeError

    outputs = []
    for grouped in (True, False):  # the fallback is the old path: one source at a time
        monkeypatch.setattr(crawl_module, "_store_together", together if grouped else fail)
        sources = {slug: add_company(session, slug, platform) for slug in pages_by_run(platform)[0]}
        session.execute(update(Source).values(failed_runs=2))
        session.commit()
        run_ids: list[int] = []
        seen = []
        for n, pages in enumerate(pages_by_run(platform)):
            run_ids.append(repo.start_run(session))
            session.commit()
            done = store_group(
                session, run_ids[-1], listings_for(session, sources, pages), NOW + timedelta(hours=12 * n)
            )
            assert done.one_by_one is not grouped
            seen.append((results(session, done), snapshot(session, run_ids)))
        outputs.append(seen)
        for model in (DeadLetter, Job, Source, Company):
            session.query(model).delete()
        session.commit()
    new_way, old_way = outputs
    assert new_way == old_way
    last = new_way[2][1]
    assert last["jobs"]["alpha", "1"]["first_seen_run_id"] == 0
    assert last["jobs"]["alpha", "3"]["missed_runs"] == 2
    assert last["jobs"]["partly", "1"]["missed_runs"] == 0
    assert last["sources"]["down"][1] == 0  # reset by run 2, untouched by the timeout after it
    assert new_way[0][1]["sources"]["down"][1] == 2  # a timeout never resets the count
    assert last["sources"]["down"][4] == 0  # first crawl run: set even by a failed first read
    assert new_way[2][0][0][3] == []  # alpha's returning job is not new


def test_one_bad_source_costs_only_itself(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sources = {slug: add_company(session, slug, core.Platform.ASHBY) for slug in ("good", "bad", "fine")}
    real: Callable[..., Any] = crawl_module.normalize_all

    def normalize(raws: Any, source: str) -> Any:
        if source == "ashby:bad":
            raise ValueError("secret title")
        return real(raws, source=source)

    monkeypatch.setattr(crawl_module, "normalize_all", normalize)
    run_id = repo.start_run(session)
    session.commit()
    pages: Pages = {slug: ([raw(slug, "1")], None) for slug in sources}
    done = store_group(session, run_id, listings_for(session, sources, pages), NOW)
    assert done.one_by_one
    assert [(s.outcome.new, s.outcome.errors) for s in done.stored] == [(1, 0), (0, 1), (1, 0)]
    assert session.scalars(select(DeadLetter.error)).all() == ["store: ValueError"]


def test_a_group_that_fails_half_way_is_undone_then_stored_once(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The jobs are written, then the group fails: the retry must see the same known and new jobs."""
    sources = {slug: add_company(session, slug, core.Platform.ASHBY) for slug in ("alpha", "beta")}
    first_run = repo.start_run(session)
    session.commit()
    first: Pages = {
        "alpha": ([raw("alpha", "1"), raw("alpha", "2")], None),
        "beta": ([raw("beta", "1")], None),
    }
    store_group(session, first_run, listings_for(session, sources, first), NOW)
    second_run = repo.start_run(session)
    session.commit()
    reached: list[int] = []

    def fail(session: Session, *_: Any) -> None:
        stmt = select(Job.id).where(Job.first_seen_run_id == second_run)
        reached.append(len(session.scalars(stmt).all()))
        raise RuntimeError

    monkeypatch.setattr(repo, "_record_crawls", fail)
    second: Pages = {"alpha": ([raw("alpha", "1"), raw("alpha", "3")], None), "beta": first["beta"]}
    done = store_group(session, second_run, listings_for(session, sources, second), NOW)
    assert reached == [1]  # alpha 3 was written before the failure
    assert done.one_by_one
    session.expire_all()
    rows = {(j.url.split("/")[-2], j.source_job_id): j for j in session.scalars(select(Job))}
    assert {k: j.first_seen_run_id for k, j in rows.items()} == {
        ("alpha", "1"): first_run,
        ("alpha", "2"): first_run,
        ("alpha", "3"): second_run,
        ("beta", "1"): first_run,
    }
    assert [s.new_job_ids for s in done.stored] == [{rows["alpha", "3"].id}, set()]
    assert rows["alpha", "2"].missed_runs == 1  # counted once, not once per attempt


def test_a_known_job_is_never_new_and_keeps_its_first_run(session: Session) -> None:
    sources = {"alpha": add_company(session, "alpha", core.Platform.ASHBY)}
    pages: Pages = {"alpha": ([raw("alpha", "1")], None)}
    first_run = repo.start_run(session)
    (first,) = store_group(session, first_run, listings_for(session, sources, pages), NOW).stored
    before = session.execute(select(Job.id, Job.first_seen, Job.first_seen_run_id)).one()
    (again,) = store_group(
        session, repo.start_run(session), listings_for(session, sources, pages), NOW
    ).stored
    assert first.new_job_ids == {before.id}
    assert again.new_job_ids == set()
    assert [c.is_new for c in again.jobs] == [False]
    assert session.execute(select(Job.id, Job.first_seen, Job.first_seen_run_id)).one() == before


def test_fifty_sources_take_a_few_statements(session: Session) -> None:
    """Each statement is a round trip: about 11 per source made storing 100 boards take 4 minutes."""
    sources = {f"c{i}": add_company(session, f"c{i}", core.Platform.ASHBY) for i in range(50)}
    pages: Pages = {slug: ([raw(slug, "1"), raw(slug, "2")], None) for slug in sources}
    listings = listings_for(session, sources, pages)
    run_id = repo.start_run(session)
    session.commit()
    statements: list[bool] = []

    def count(conn: Any, cursor: Any, statement: str, params: Any, context: Any, executemany: bool) -> None:
        statements.append(executemany)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", count)
    try:
        for group in in_groups(listings, lambda x: x.plan.company.slug, alone=lambda _: False):
            assert not store_group(session, run_id, group, NOW).one_by_one
    finally:
        event.remove(connection, "before_cursor_execute", count)
    assert len(statements) <= 16
    assert not any(statements)  # an executemany is one event but many statements


def test_groups_keep_order_and_never_hold_a_company_twice() -> None:
    items = ["a1", "b1", "a2", "x!", "c1", "d1", "e1"]
    groups = list(in_groups(items, lambda i: i[0], alone=lambda i: i.endswith("!"), size=2))
    assert groups == [["a1", "b1"], ["a2"], ["x!"], ["c1", "d1"], ["e1"]]
    assert list(in_groups([], str, alone=bool)) == []


def test_a_company_twice_in_one_group_is_refused(session: Session) -> None:
    batch = repo.JobBatch(source_id=1, company_id=1, jobs=[], complete=True, ok=True)
    with pytest.raises(ValueError, match="only once"):
        repo.upsert_job_batches(
            session, run_id=1, batches=[batch, dataclasses.replace(batch, source_id=2)], crawled_at=NOW
        )
