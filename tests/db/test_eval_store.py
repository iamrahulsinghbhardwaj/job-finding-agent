"""The evals against the test database: label storage, pools, the labelling loop, a whole eval."""

from typing import cast

import pytest
from openai import AsyncOpenAI
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from evals import store
from evals.label import Card, Postings, label_cards
from evals.run_eval import NOISE_MARK, EvalOptions, run_eval
from evals.store import RANKED, REJECTED
from jobagent.core.models import NormalizedJob
from jobagent.db import repo
from jobagent.db.models import EvalLabel, EvalResult, Ranking
from tests.db.conftest import needs_db
from tests.evals.helpers import HASH, PROFILE, ScoringClient, company, stored
from tests.llm_fakes import WordTokenizer

pytestmark = needs_db

REGISTRY = {"acme": company()}


def seed(session: Session, jobs: list[NormalizedJob]) -> dict[str, int]:
    """Store jobs (with their descriptions) for company acme; return source job id -> job id."""
    sources = repo.sync_registry(session, [company()])
    run_id = repo.start_run(session)
    repo.upsert_jobs(
        session, run_id=run_id, source_id=sources[("acme", "greenhouse", "acme")], jobs=jobs, complete=False
    )
    found = repo.job_ids_for(session, [(j.company_slug, j.source_job_id) for j in jobs])
    ids = {key[1]: job_id for key, (job_id, _) in found.items()}
    repo.save_descriptions(
        session, {ids[j.source_job_id]: j.description_text for j in jobs if j.description_text}
    )
    return ids


def rank_row(
    job_id: int, score: int, *, model: str = "gpt-5.4-mini", effective_hash: str = HASH
) -> dict[str, object]:
    fit = "High" if score >= 75 else "Medium" if score >= 50 else "Low"
    return {
        "job_id": job_id,
        "profile_version": 1,
        "effective_profile_hash": effective_hash,
        "model": model,
        "score": score,
        "fit": fit,
        "reason": f"Reason {job_id}.",
    }


# --- labels --------------------------------------------------------------------------------------


def test_labels_are_keyed_by_slug_and_source_id_and_the_latest_wins(session: Session) -> None:
    key = ("acme", "job-1")
    assert store.save_label(session, key, 1, RANKED) is None
    assert store.save_label(session, key, 2, REJECTED) == (1, RANKED)
    [row] = store.labels(session).values()
    assert (row.company_slug, row.source_job_id, row.label, row.shown_as) == ("acme", "job-1", 2, REJECTED)

    store.restore_label(session, key, (1, RANKED))
    assert store.labels(session)[key].label == 1
    store.restore_label(session, key, None)
    assert store.labels(session) == {}


def test_a_label_outside_0_to_2_is_refused(session: Session) -> None:
    with pytest.raises(IntegrityError), session.begin_nested():
        store.save_label(session, ("acme", "1"), 3, RANKED)


# --- pools and jobs ------------------------------------------------------------------------------


def test_pools_split_ranked_and_unranked_jobs(session: Session) -> None:
    ids = seed(session, [stored(str(i), text=f"Posting {i}.").job for i in range(1, 6)])
    repo.upsert_rankings(
        session,
        [
            rank_row(ids["1"], 80),
            rank_row(ids["2"], 40, model="rule"),  # rule fallback: not in the ranked pool
            rank_row(ids["3"], 60, effective_hash="f" * 64),  # another profile: unranked for this one
        ],
    )
    ranked = store.ranked_pool(session, HASH)
    assert [(r.stored.key, r.fit, r.reason) for r in ranked] == [
        (("acme", "1"), "High", f"Reason {ids['1']}.")
    ]
    assert ranked[0].stored.job.description_text == "Posting 1."
    assert ranked[0].stored.job.country == "IN"  # rebuilt through the normalizer
    assert {s.key[1] for s in store.unranked_jobs(session, HASH)} == {"3", "4", "5"}


def test_jobs_for_finds_by_key_and_stored_scores_skip_rule_rows(session: Session) -> None:
    ids = seed(session, [stored("a").job, stored("b").job])
    repo.upsert_rankings(session, [rank_row(ids["a"], 77), rank_row(ids["b"], 30, model="rule")])
    found = store.jobs_for(session, [("acme", "a"), ("acme", "b"), ("acme", "zzz"), ("other", "a")])
    assert set(found) == {("acme", "a"), ("acme", "b")}
    assert found[("acme", "a")].job_id == ids["a"]
    assert store.stored_scores(session, ids.values(), HASH) == {ids["a"]: 77}
    assert store.jobs_for(session, []) == {}


# --- the labelling loop --------------------------------------------------------------------------


async def test_label_loop_saves_skips_opens_and_undoes(session: Session) -> None:
    cards = [Card(stored(str(i), text="Requirements\nGo"), RANKED, "Acme", "r", "High") for i in (1, 2, 3)]
    script = iter(["x", "2", "o", "1", "u", "0", "s"])
    said: list[str] = []
    opened: list[str] = []
    summary = await label_cards(
        session,
        cards,
        postings=Postings(None, REGISTRY),
        ask=lambda _: next(script),
        say=said.append,
        open_url=opened.append,
    )
    labels = {key: row.label for key, row in store.labels(session).items()}
    assert labels == {("acme", "1"): 2, ("acme", "2"): 0}  # card 2: 1, undone, then 0
    assert summary.saved == {2: 1, 0: 1}
    assert (summary.skipped, summary.quit) == (1, False)
    assert opened == ["https://example.com/acme/2"]
    assert "type 2, 1, 0, o, s, u or q" in said
    assert "undone: showing that card again" in said
    assert sum("[2/3]" in line for line in said) == 2  # card 2 shown twice
    assert all("requirements: Go" in line for line in said if line.startswith("\n["))


async def test_label_loop_undo_restores_an_earlier_label_and_eof_quits(session: Session) -> None:
    store.save_label(session, ("acme", "1"), 0, RANKED)
    cards = [Card(stored(i, text="x"), REJECTED, "Acme", None, "location") for i in ("1", "2")]
    script = iter(["2", "u"])  # label card 1, undo it (back on card 1), then end of input

    def ask(_: str) -> str:
        try:
            return next(script)
        except StopIteration:
            raise EOFError from None

    summary = await label_cards(
        session,
        cards,
        postings=Postings(None, REGISTRY),
        ask=ask,
        say=lambda _: None,
        open_url=lambda _: None,
    )
    assert summary.quit
    assert summary.saved == {}
    row = store.labels(session)[("acme", "1")]
    assert (row.label, row.shown_as) == (0, RANKED)  # the earlier label is back


# --- a whole eval --------------------------------------------------------------------------------

GRADES = [2, 2, 2, 2, 1, 1, 1, 1, 0, 0, 0, 0]


def seed_labelled(session: Session) -> dict[str, int]:
    """12 passing jobs whose fake score follows the label (a perfect ranker), stored scores reversed,
    plus one filter-rejected job labelled 'would apply'."""
    jobs = [stored(f"j{i:02d}", text=f"SCORE={95 - 5 * i}").job for i in range(len(GRADES))]
    jobs.append(stored("mgr", title="Engineering Manager", text="SCORE=99").job)
    ids = seed(session, jobs)
    repo.upsert_rankings(session, [rank_row(ids[f"j{i:02d}"], 10 + 5 * i) for i in range(len(GRADES))])
    for i, grade in enumerate(GRADES):
        store.save_label(session, ("acme", f"j{i:02d}"), grade, RANKED)
    store.save_label(session, ("acme", "mgr"), 2, REJECTED)
    store.save_label(session, ("acme", "gone"), 2, RANKED)
    return ids


async def evaluate(session: Session, client: ScoringClient, **options: object) -> list[str]:
    report = await run_eval(
        session,
        client=cast(AsyncOpenAI, client),
        registry=REGISTRY,
        profile=PROFILE,
        effective_hash=HASH,
        tokenizer=WordTokenizer(),
        options=EvalOptions(model="gpt-5.4-mini", **options),  # type: ignore[arg-type]
    )
    assert report.code == 0, report.lines
    return report.lines


def row(lines: list[str], name: str) -> list[str]:
    return next(line for line in lines if line.startswith(name)).split()


async def test_a_whole_eval_then_a_noise_check_then_a_marked_change(session: Session) -> None:
    seed_labelled(session)
    rankings = session.scalar(select(func.count()).select_from(Ranking))

    client = ScoringClient()
    lines = await evaluate(session, client)
    assert client.calls == 12  # the rejected job is not re-ranked
    assert (
        lines[0]
        == "eval: 12 labelled jobs pass the filter (4 would apply, 4 maybe, 4 no); 1 labels not found"
    )
    assert row(lines, "precision@10")[1:4] == ["0.400", "0.200", "-"]  # now perfect; stored reversed
    assert row(lines, "mrr")[1:3] == ["1.000", "0.111"]  # stored: first relevant at 9
    assert row(lines, "ndcg@10")[1] == "1.000"
    assert "noise floor: none yet for this model and --repeat (run with --noise-check)" in lines
    assert "filter: 1 of 1 rejected jobs labelled 'would apply'" in lines
    assert any(line.startswith("cost $") and "12 calls, 0 rule-score fallbacks" in line for line in lines)
    assert session.scalar(select(func.count()).select_from(Ranking)) == rankings  # production untouched

    noisy = ScoringClient(jitter=-60, round_size=12)  # the second ranking pushes every job down by 60
    lines = await evaluate(session, noisy, noise_check=True)
    assert noisy.calls == 24
    assert row(lines, "precision@10")[1:] == ["0.400", "0.400", "0.000"]
    noise = store.last_result(session, store.NOISE)
    assert noise is not None
    assert (noise.model, noise.repeat) == ("gpt-5.4-mini", 1)

    lines = await evaluate(session, ScoringClient())
    assert any(line.startswith("last: eval ") for line in lines)
    assert row(lines, "precision@10")[3:] == ["0.400", "+0.000", "~", "(noise)"]
    assert any(line.startswith("noise floor: noise check ") for line in lines)
    assert session.scalar(select(func.count()).select_from(EvalResult)) == 3
    assert all(
        NOISE_MARK in line for line in lines if line.startswith(("precision", "recall", "mrr", "ndcg"))
    )


async def test_eval_output_has_counts_and_metrics_only(session: Session) -> None:
    seed_labelled(session)
    text = "\n".join(await evaluate(session, ScoringClient(), save=False))
    for private in ("Senior Backend Engineer", "Engineering Manager", "SCORE=", "example.com", "Reason "):
        assert private not in text
    assert session.scalar(select(func.count()).select_from(EvalResult)) == 0  # --no-save


async def test_eval_needs_ten_labelled_jobs(session: Session) -> None:
    seed(session, [stored("1").job])
    store.save_label(session, ("acme", "1"), 2, RANKED)
    client = ScoringClient()
    report = await run_eval(
        session,
        client=cast(AsyncOpenAI, client),
        registry=REGISTRY,
        profile=PROFILE,
        effective_hash=HASH,
        tokenizer=WordTokenizer(),
        options=EvalOptions(model="gpt-5.4-mini"),
    )
    assert report.code == 1
    assert "need at least 10" in report.lines[-1]
    assert client.calls == 0
    assert session.scalar(select(func.count()).select_from(EvalLabel)) == 1
