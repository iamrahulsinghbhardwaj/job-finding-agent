"""pipeline/signals.detect against the test database: each rule, idempotency, size history, first crawl."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from jobagent.core.models import Platform
from jobagent.db import board_checks, repo
from jobagent.db import signals as store
from jobagent.db.models import Company, CompanySize, Job, Signal, Source
from jobagent.pipeline.signals import detect
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import startup

pytestmark = needs_db

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)


def signals(session: Session) -> list[tuple[str, str, str | None]]:
    rows = session.execute(select(Signal.kind, Signal.dedupe_key, Signal.detail).order_by(Signal.id))
    return [(r.kind, r.dedupe_key, r.detail) for r in rows]


def board(session: Session, company_id: int, first_crawl_run_id: int | None) -> int:
    board_checks.save_source(session, company_id, Platform.ASHBY, f"board-{company_id}")
    source_id = session.execute(select(Source.id).where(Source.company_id == company_id)).scalar_one()
    session.execute(
        update(Source).where(Source.id == source_id).values(first_crawl_run_id=first_crawl_run_id)
    )
    return source_id


def add_job(
    session: Session, company_id: int, source_id: int, job_id: str, title: str, run_id: int, seen: datetime
) -> None:
    session.add(
        Job(
            company_id=company_id,
            source_id=source_id,
            source_job_id=job_id,
            title=title,
            url=f"https://jobs.example.com/{job_id}",
            first_seen=seen,
            last_seen=seen,
            first_seen_run_id=run_id,
            last_seen_run_id=run_id,
        )
    )
    session.flush()


def runs(session: Session, n: int) -> list[int]:
    return [repo.start_run(session) for _ in range(n)]


# --- new_batch ------------------------------------------------------------------------------------------


def set_batch(session: Session, company_id: int, batch: str) -> None:
    session.execute(update(Company).where(Company.id == company_id).values(yc_batch=batch))


def test_new_batch_with_companies_of_future_batches(session: Session) -> None:
    """The live shape of December 2026: YC already lists companies of three batches to come."""
    for batch in ("X26", "S26", "F26", "W27", "X27", "S27", ""):
        set_batch(session, startup(session, f"co-{batch.lower()}"), batch)

    report = detect(session, datetime(2026, 12, 31, 12, 23, tzinfo=UTC))

    assert sorted(key for _, key, _ in signals(session)) == ["F26", "S26"]
    assert report.added == {"new_batch": 2}

    new_year = datetime(2027, 1, 1, 1, 20, tzinfo=UTC)
    assert detect(session, new_year).added == {"new_batch": 1}  # W27 starts; F26 is not stored again
    assert detect(session, new_year + timedelta(hours=11)).added == {}
    rows = session.execute(select(Signal.dedupe_key, Signal.occurred_at)).all()
    assert {r.dedupe_key: r.occurred_at for r in rows} == {  # dated by the batch's start
        "S26": datetime(2026, 7, 1, tzinfo=UTC),
        "F26": datetime(2026, 10, 1, tzinfo=UTC),
        "W27": datetime(2027, 1, 1, tzinfo=UTC),
    }


# --- first_eng_post and new_role ------------------------------------------------------------------------


def test_jobs_from_a_boards_first_crawl_are_never_new(session: Session) -> None:
    first, second = runs(session, 2)
    company = startup(session)
    source = board(session, company, first)
    add_job(session, company, source, "a", "Founding Engineer", first, NOW - timedelta(days=1))

    assert detect(session, NOW).added == {}  # already open when we found the board
    assert signals(session) == []
    # a later run stores an engineering job: a new role, but not the first engineering post
    add_job(session, company, source, "b", "Backend Engineer", second, NOW)
    detect(session, NOW)
    assert signals(session) == [("new_role", "b", "Backend Engineer")]


def test_first_engineering_post_after_a_board_with_none(session: Session) -> None:
    first, second, third = runs(session, 3)
    company = startup(session)
    source = board(session, company, first)  # first crawl: only a sales role
    add_job(session, company, source, "s", "Account Executive", first, NOW - timedelta(days=20))
    add_job(session, company, source, "e1", "Founding Engineer", second, NOW - timedelta(days=2))
    add_job(session, company, source, "e2", "Backend Engineer", third, NOW - timedelta(days=1))

    report = detect(session, NOW)

    assert sorted(signals(session)) == [
        ("first_eng_post", "e1", "Founding Engineer"),  # the earliest engineering job only
        ("new_role", "e1", "Founding Engineer"),
        ("new_role", "e2", "Backend Engineer"),
    ]
    assert report.added == {"first_eng_post": 1, "new_role": 2}


def test_an_ml_engineer_post_gives_no_signal_but_was_the_first(session: Session) -> None:
    first, second, third = runs(session, 3)
    company = startup(session)
    source = board(session, company, first)
    add_job(session, company, source, "ml", "Founding ML Engineer", second, NOW - timedelta(days=2))
    add_job(session, company, source, "be", "Backend Engineer", third, NOW - timedelta(days=1))

    detect(session, NOW)

    assert signals(session) == [("new_role", "be", "Backend Engineer")]  # not "first engineering role"


def test_new_role_only_within_7_days_and_only_engineering(session: Session) -> None:
    first, later = runs(session, 2)
    company = startup(session)
    source = board(session, company, first)
    add_job(session, company, source, "old", "Backend Engineer", first, NOW - timedelta(days=60))
    add_job(session, company, source, "8d", "Platform Engineer", later, NOW - timedelta(days=8))
    add_job(session, company, source, "6d", "Senior Engineer", later, NOW - timedelta(days=6))
    add_job(session, company, source, "pm", "Product Manager", later, NOW - timedelta(days=1))

    detect(session, NOW)

    assert [(kind, key) for kind, key, _ in signals(session) if kind == "new_role"] == [("new_role", "6d")]


def test_registry_companies_never_get_signals(session: Session) -> None:
    first, second = runs(session, 2)
    company = startup(session, "acme", source="registry")  # unreviewed, not a confirmed startup
    source = board(session, company, first)
    add_job(session, company, source, "x", "Backend Engineer", second, NOW)
    assert detect(session, NOW).added == {}


# --- team_growth ----------------------------------------------------------------------------------------


def size(session: Session, company_id: int, team_size: int, days_ago: int) -> None:
    store.record_team_size(session, company_id, team_size, observed_at=NOW - timedelta(days=days_ago))
    session.execute(update(Company).where(Company.id == company_id).values(team_size=team_size))


def test_team_growth_needs_20_percent_and_3_people_over_30_days(session: Session) -> None:
    plus_two, plus_three, too_recent = (startup(session, s) for s in ("plus-two", "plus-three", "recent"))
    for company in (plus_two, plus_three):
        size(session, company, 10, 45)
    size(session, too_recent, 10, 20)  # the baseline must be 30+ days old
    size(session, plus_two, 12, 2)
    size(session, plus_three, 13, 2)
    size(session, too_recent, 20, 1)

    detect(session, NOW)

    assert signals(session) == [("team_growth", "to:13", "10 -> 13")]
    occurred = session.execute(select(Signal.occurred_at)).scalar_one()
    assert occurred == NOW - timedelta(days=2)  # when the new size was stored


def test_size_history_stores_changes_only(session: Session) -> None:
    company = startup(session)
    assert store.record_team_size(session, company, 10, observed_at=NOW - timedelta(days=40))
    assert not store.record_team_size(session, company, 10, observed_at=NOW - timedelta(days=10))
    assert store.record_team_size(session, company, 14, observed_at=NOW)
    sizes = session.execute(select(CompanySize.team_size).order_by(CompanySize.observed_at)).scalars().all()
    assert sizes == [10, 14]
    assert store.sizes_at(session, NOW - timedelta(days=30)) == {company: (10, NOW - timedelta(days=40))}


def test_yc_upsert_records_the_size_history(session: Session) -> None:
    kwargs = {"registry_slugs": frozenset(), "slug": "acme", "name": "Acme", "yc_batch": "F26"}
    repo.upsert_yc_company(session, team_size=8, **kwargs)  # type: ignore[arg-type]
    repo.upsert_yc_company(session, team_size=8, **kwargs)  # type: ignore[arg-type]
    repo.upsert_yc_company(session, team_size=12, **kwargs)  # type: ignore[arg-type]
    repo.upsert_yc_company(session, team_size=None, **kwargs)  # type: ignore[arg-type]
    sizes = session.execute(select(CompanySize.team_size).order_by(CompanySize.id)).scalars().all()
    assert sizes == [8, 12]


# --- idempotency ----------------------------------------------------------------------------------------


def test_detect_twice_stores_nothing_new(session: Session) -> None:
    first, second = runs(session, 2)
    company = startup(session)
    set_batch(session, company, "F26")
    source = board(session, company, first)
    add_job(session, company, source, "e", "Backend Engineer", second, NOW)
    size(session, company, 10, 40)
    size(session, company, 13, 1)

    once = detect(session, NOW)
    stored = signals(session)
    again = detect(session, NOW + timedelta(hours=12))  # the evening run

    assert once.added == {"new_batch": 1, "first_eng_post": 1, "new_role": 1, "team_growth": 1}
    assert again.added == {}
    assert signals(session) == stored
    # the same size reached, seen by two runs: still one team_growth signal ("to:13")
    assert [k for kind, k, _ in stored if kind == "team_growth"] == ["to:13"]


# --- first crawl ----------------------------------------------------------------------------------------


def test_mark_first_crawl_keeps_the_first_run(session: Session) -> None:
    first, second = runs(session, 2)
    source = board(session, startup(session), None)
    repo.mark_first_crawl(session, source, first)
    repo.mark_first_crawl(session, source, second)
    assert session.execute(select(Source.first_crawl_run_id).where(Source.id == source)).scalar_one() == first
