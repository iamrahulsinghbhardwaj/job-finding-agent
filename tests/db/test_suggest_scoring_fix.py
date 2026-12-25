"""fix-suggest-scoring against the test database: picks from every candidate, daily calls only for
missing or stale fits, the prompt hash, the "No sponsorship" exclusion, --score-all, --preview,
--clear-unshown and the visa relabel."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from jobagent.core import llm
from jobagent.db import outreach, repo
from jobagent.db import suggest as store
from jobagent.db.models import CompanyFit, DigestItem, Job, Outreach
from jobagent.db.signals import add_signal
from jobagent.jobs.visa import relabels
from jobagent.pipeline import suggest
from jobagent.pipeline.suggest import CachedFit
from tests.db.conftest import needs_db
from tests.db.test_suggest_store import HASH, MODEL, NOW, FitByName, open_job, run_day, startup, sync
from tests.llm_fakes import WordTokenizer

pytestmark = needs_db


def counts(session: Session) -> tuple[int, int]:
    rows = session.scalar(select(func.count()).select_from(Outreach)) or 0
    fits = session.scalar(select(func.count()).select_from(CompanyFit)) or 0
    return rows, fits


def seed_fit(session: Session, company_id: int, fit: int, *, prompt_hash: str = suggest.PROMPT_HASH) -> None:
    store.save_fits(
        session,
        [CachedFit(company_id, HASH, MODEL, fit, "why", "angle", 0, NOW - timedelta(days=1), prompt_hash)],
    )


def us_job(session: Session, company_id: int, label: str, n: int = 1) -> None:
    """n active US jobs with this visa label (one source for the company)."""
    first = session.get(Job, open_job(session, company_id, ranked=False, country="US"))
    assert first is not None
    first.visa_label = label
    for i in range(1, n):
        session.add(
            Job(
                company_id=company_id,
                source_id=first.source_id,
                source_job_id=f"u{company_id}-{i}",
                title="Backend Engineer",
                url="https://example.com/j",
                country="US",
                visa_label=label,
            )
        )
    session.flush()


# --- picking from every candidate ----------------------------------------------------------------


async def test_picks_come_from_every_candidate_not_a_top_thirty(session: Session) -> None:
    ids = [startup(session, f"co{i:02d}") for i in range(35)]
    for cid in ids[:34]:  # 34 companies with a fresh signal and roles: high pre-scores
        open_job(session, cid)
        add_signal(session, company_id=cid, kind="new_role", occurred_at=NOW, job_id=f"s{cid}")
    fake = FitByName({f"Co{i:02d}": 40 for i in range(34)} | {"Co34": 95})  # the quiet one fits best
    run = await run_day(session, fake)
    assert len(fake.requests) == 35  # everyone got a fit, not just a top 30
    slugs = session.scalars(select(Outreach.company_id).where(Outreach.id.in_(run.outreach_ids)))
    assert ids[34] in set(slugs)


async def test_daily_calls_go_only_to_missing_or_stale_fits_in_priority_order(session: Session) -> None:
    fresh = [startup(session, f"ok{i}") for i in range(3)]
    for cid in fresh:
        seed_fit(session, cid, 60)
    stale = startup(session, "stale")
    seed_fit(session, stale, 60, prompt_hash="")  # made before migration 0016: stale
    busy = startup(session, "busy")
    open_job(session, busy)  # higher pre-score than "quiet": scored first
    startup(session, "quiet")
    tokenizer = WordTokenizer()
    items = {i.company.slug: i for i in suggest.candidate_pool(session, NOW).items}
    one = suggest.prompt_tokens(tokenizer, suggest.build_messages(sync().profile, items["quiet"]))
    fake = FitByName()
    run = await run_day(session, fake, budget=2 * (one + suggest.MAX_OUTPUT_TOKENS) + 100)
    assert run.report.cached == 3
    assert run.report.needed == 3
    assert fake.names() == ["Busy", "Stale"]  # pre-score order; "quiet" waits for the budget
    assert run.report.fallback[suggest.BUDGET] == 1
    fit = session.get(CompanyFit, stale)
    assert fit is not None
    assert fit.prompt_hash == suggest.PROMPT_HASH


async def test_a_prompt_change_rescores_cached_fits(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    startup(session, "alpha")
    await run_day(session, FitByName())
    session.execute(update(Outreach).values(status=outreach.CLOSED, cool_off_until=None))
    monkeypatch.setattr(suggest, "PROMPT_HASH", "f" * 16)  # as if the rubric had changed
    fake = FitByName()
    await run_day(session, fake, now=NOW + timedelta(days=1))
    assert fake.names() == ["Alpha"]


# --- the "No sponsorship" exclusion --------------------------------------------------------------


async def test_clear_no_sponsorship_companies_are_excluded_unknowns_kept(session: Session) -> None:
    clear = startup(session, "clearno")
    us_job(session, clear, "No sponsorship", n=2)
    mixed = startup(session, "mixed")
    us_job(session, mixed, "No sponsorship", n=2)
    one = session.scalars(select(Job).where(Job.company_id == mixed).order_by(Job.id)).first()
    assert one is not None
    one.visa_label = "Unknown"  # one job that says nothing: the company is unknown, not a clear no
    session.flush()
    us_job(session, startup(session, "unknownjob"), "Unknown")
    startup(session, "nojobs")
    pool = suggest.candidate_pool(session, NOW)
    assert pool.excluded_no_sponsorship == 1
    assert {i.company.slug for i in pool.items} == {"mixed", "unknownjob", "nojobs"}
    assert mixed in {i.company.id for i in pool.items}
    run = await run_day(session, FitByName())
    assert run.report.excluded_no_sponsorship == 1


# --- --score-all ---------------------------------------------------------------------------------


async def score_all(
    session: Session, fake: FitByName, commits: list[int], *, max_tokens: int = 10_000_000
) -> suggest.ScoreAllReport:
    return await suggest.score_all(
        session,
        client=fake,  # type: ignore[arg-type]
        profile=sync(),
        model=MODEL,
        tokenizer=WordTokenizer(),
        max_tokens=max_tokens,
        ledger=llm.LlmLedger(),
        now=NOW,
        commit=lambda: commits.append(1),
        concurrency=1,
    )


async def test_score_all_scores_every_candidate_without_a_valid_fit_in_batches(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggest, "SCORE_ALL_BATCH", 2)
    done = startup(session, "done")
    seed_fit(session, done, 70)
    for i in range(5):
        startup(session, f"co{i}")
    commits: list[int] = []
    fake = FitByName()
    report = await score_all(session, fake, commits)
    assert (report.candidates, report.already_valid, report.needed, report.llm) == (6, 1, 5, 5)
    assert len(fake.requests) == 5
    assert len(commits) == 3  # 2 + 2 + 1
    rows, fits = counts(session)
    assert (rows, fits) == (0, 6)  # writes company_fit only: no outreach rows


async def test_score_all_stops_at_its_cap_and_a_rerun_resumes(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggest, "SCORE_ALL_BATCH", 2)
    for i in range(5):
        startup(session, f"co{i}")
    tokenizer = WordTokenizer()
    item = suggest.candidate_pool(session, NOW).items[0]
    one = (
        suggest.prompt_tokens(tokenizer, suggest.build_messages(sync().profile, item))
        + suggest.MAX_OUTPUT_TOKENS
    )
    # Each call reserves `one` and settles at the fake's usage (1000 in + 200 out). Batches of 2 reserve
    # together: the cap fits calls 1-2, then 3 (on 2 settled) but not 4, and not 5 (on 3 settled).
    spent = 1000 + 200
    cap = 2 * spent + one + 50
    assert 2 * one <= cap < min(2 * spent + 2 * one, 3 * spent + one)
    first = await score_all(session, FitByName(), [], max_tokens=cap)
    assert first.llm == 3
    assert first.fallback[suggest.BUDGET] == 2
    assert "not scored: budget 2" in first.summary()
    fake = FitByName()
    second = await score_all(session, fake, [])
    assert (second.already_valid, second.needed, second.llm) == (3, 2, 2)
    assert len(fake.requests) == 2


async def test_the_score_all_estimate_counts_what_it_would_score(session: Session) -> None:
    seed_fit(session, startup(session, "done"), 70)
    for i in range(3):
        startup(session, f"co{i}")
    estimate = suggest.estimate(session, sync(), WordTokenizer(), model=MODEL, now=NOW)
    assert (estimate.candidates, estimate.calls) == (4, 3)
    assert estimate.cost_usd is not None
    assert counts(session) == (0, 1)  # read only


def test_the_migration_check(session: Session) -> None:
    assert store.has_prompt_hash(session)


# --- --preview -----------------------------------------------------------------------------------


async def test_preview_ranks_cached_fits_and_writes_nothing(session: Session) -> None:
    for i, fit in enumerate((50, 90, 70)):
        seed_fit(session, startup(session, f"co{i}", niche="same" if i else "other"), fit)
    startup(session, "nofit")
    before = counts(session)
    result = suggest.preview(
        session, effective_hash=HASH, weights=suggest.weights_from(None), now=NOW, size=10
    )
    assert counts(session) == before
    assert [c.item.company.slug for c in result.top] == ["co1", "co2", "co0"]  # niche cap 2 of "same"
    assert (result.candidates, result.with_fit) == (4, 3)


# --- --clear-unshown -----------------------------------------------------------------------------


def test_clear_unshown_finds_only_untouched_never_shown_suggester_rows(session: Session) -> None:
    score = {"final": 50.0}
    plain = outreach.suggest(session, startup(session, "plain"), now=NOW, score=score)
    drafted = outreach.suggest(session, startup(session, "drafted"), now=NOW, score=score)
    outreach.advance(session, drafted.id, outreach.DRAFTED, now=NOW + timedelta(hours=1))
    outreach.suggest(session, startup(session, "manual"), now=NOW)  # not made by the suggester
    shown_company = startup(session, "shown")
    shown = outreach.suggest(session, shown_company, now=NOW, score=score)
    run_id = repo.start_run(session)
    session.add(DigestItem(run_id=run_id, number=1, kind="company", ref_id=shown_company))
    repo.begin_digest(session, run_id, [], "<shown@test>")
    repo.mark_digest_sent(session, run_id, "gmail-1")
    session.flush()

    assert store.unshown_suggestions(session) == [plain.id]
    assert store.delete_outreach(session, [plain.id]) == 1
    assert session.get(Outreach, plain.id) is None
    assert session.get(Outreach, shown.id) is not None
    assert store.delete_outreach(session, []) == 0


# --- visa relabel --------------------------------------------------------------------------------


def test_relabel_turns_a_london_citizens_only_job_into_unknown(session: Session) -> None:
    company = startup(session, "acme")
    london = open_job(session, company, ranked=False, country="GB")
    us = open_job(session, startup(session, "beta"), ranked=False, country="US")
    for job_id, place in ((london, "London, UK"), (us, "San Francisco, CA")):
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(visa_text="US citizen/visa only", visa_label="No sponsorship", location_raw=place)
        )
    changes = relabels(repo.jobs_with_visa_text(session))
    assert changes == {london: "Unknown"}
    repo.save_visa_labels(session, changes)
    job = session.get(Job, london)
    assert job is not None
    session.refresh(job)
    assert job.visa_label == "Unknown"
