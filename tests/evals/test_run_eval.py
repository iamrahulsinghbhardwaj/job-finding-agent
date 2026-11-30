"""evals/run_eval.py without a database: the eval set, scoring with repeats, the output table."""

import re
from typing import cast

import pytest
from openai import AsyncOpenAI

from evals import run_eval
from evals.run_eval import (
    NOISE_MARK,
    change_cell,
    eval_set,
    eval_table,
    filter_line,
    noise_floor,
    prompt_hash,
    score,
)
from jobagent.core.llm import LlmLedger
from jobagent.pipeline import rank
from tests.evals.helpers import HASH, PROFILE, ScoringClient, company, stored
from tests.llm_fakes import WordTokenizer

REGISTRY = {"acme": company()}


def test_eval_set_splits_passing_rejected_and_missing() -> None:
    jobs = {
        ("acme", "1"): stored("1"),
        ("acme", "2"): stored("2"),
        ("acme", "3"): stored("3", title="Engineering Manager"),
        ("acme", "4"): stored("4", location="Austin, TX, United States"),
        ("gone", "5"): stored("5", slug="gone"),
    }
    labels = {
        ("acme", "1"): 2,
        ("acme", "2"): 0,
        ("acme", "3"): 2,
        ("acme", "4"): 1,
        ("gone", "5"): 2,
        ("acme", "9"): 2,
    }
    result = eval_set(labels, jobs, REGISTRY)
    assert [j.key for j in result.jobs] == [("acme", "1"), ("acme", "2")]
    assert result.grades == {("acme", "1"): 2, ("acme", "2"): 0}
    assert (result.rejected_labelled, result.rejected_would_apply) == (2, 1)
    assert result.missing == 2  # job 9 is gone; company "gone" left the registry


def test_filter_line() -> None:
    result = eval_set({("acme", "3"): 2}, {("acme", "3"): stored("3", title="Engineering Manager")}, REGISTRY)
    assert filter_line(result) == "filter: 1 of 1 rejected jobs labelled 'would apply'"
    assert filter_line(eval_set({}, {}, REGISTRY)).startswith("filter: no labelled job is filter-rejected")


async def test_score_averages_over_repeats_through_the_real_ranker() -> None:
    jobs = [stored("1", text="SCORE=80"), stored("2", text="SCORE=40")]
    client = ScoringClient(jitter=10, round_size=2)  # the second ranking adds 10 to each job
    ledger = LlmLedger()
    result = await score(
        cast(AsyncOpenAI, client),
        jobs,
        REGISTRY,
        PROFILE,
        HASH,
        model="gpt-5.4-mini",
        tokenizer=WordTokenizer(),
        budget=rank.TokenBudget(10_000_000),
        ledger=ledger,
        repeat=2,
    )
    assert client.calls == 4
    assert len(ledger.calls) == 4
    assert result.scores == {("acme", "1"): 85.0, ("acme", "2"): 45.0}  # (80 + 90) / 2, (40 + 50) / 2
    assert result.fallbacks == 0


async def test_score_counts_rule_fallbacks_when_the_budget_runs_out() -> None:
    result = await score(
        cast(AsyncOpenAI, ScoringClient()),
        [stored("1", text="SCORE=80")],
        REGISTRY,
        PROFILE,
        HASH,
        model="gpt-5.4-mini",
        tokenizer=WordTokenizer(),
        budget=rank.TokenBudget(1),
        ledger=LlmLedger(),
        repeat=1,
    )
    assert result.fallbacks == 1


def test_change_cell_marks_changes_within_the_noise_floor() -> None:
    assert change_cell(0.7, 0.6, None) == "+0.100"
    assert change_cell(0.7, 0.6, 0.1) == f"+0.100  {NOISE_MARK}"  # equal to the floor: noise
    assert change_cell(0.7, 0.6, 0.05) == "+0.100"
    assert change_cell(0.5, 0.6, 0.2) == f"-0.100  {NOISE_MARK}"
    assert change_cell(0.6, 0.6, 0.0) == f"+0.000  {NOISE_MARK}"
    assert change_cell(None, 0.6, 0.1) == "n/a"
    assert change_cell(0.6, None, 0.1) == "n/a"


def test_noise_floor_is_the_absolute_difference() -> None:
    first = {"precision@10": 0.7, "recall@20": 0.5, "mrr": 1.0, "ndcg@10": None}
    second = {"precision@10": 0.6, "recall@20": 0.55, "mrr": 1.0, "ndcg@10": 0.8}
    assert noise_floor(first, second) == pytest.approx(
        {"precision@10": 0.1, "recall@20": 0.05, "mrr": 0.0, "ndcg@10": None}
    )


def test_eval_table_columns_and_noise_marks() -> None:
    now = {"precision@10": 0.7, "recall@20": 0.5, "mrr": 1.0, "ndcg@10": 0.81}
    stored_m = {"precision@10": 0.6, "recall@20": 0.5, "mrr": 0.5, "ndcg@10": 0.7}
    last = {"precision@10": 0.6, "recall@20": 0.5, "mrr": 1.0, "ndcg@10": 0.8}
    floor = {"precision@10": 0.05, "recall@20": 0.0, "mrr": 0.0, "ndcg@10": 0.02}
    lines = eval_table(now, stored_m, last, floor)
    assert lines[0].split() == ["metric", "now", "stored", "last", "change"]
    assert lines[1].split() == ["precision@10", "0.700", "0.600", "0.600", "+0.100"]
    assert lines[4].split()[:5] == ["ndcg@10", "0.810", "0.700", "0.800", "+0.010"]
    assert lines[4].endswith(NOISE_MARK)


def test_eval_table_without_a_last_eval() -> None:
    now = {"precision@10": 0.7, "recall@20": None, "mrr": 1.0, "ndcg@10": 0.81}
    lines = eval_table(now, now, None, None)
    assert lines[2].split() == ["recall@20", "n/a", "n/a", "-", "-"]


def test_prompt_hash_is_stable_and_follows_the_rubric(monkeypatch: pytest.MonkeyPatch) -> None:
    first = prompt_hash()
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    assert prompt_hash() == first
    monkeypatch.setattr(rank, "RUBRIC", rank.RUBRIC + " Prefer Go.")
    assert prompt_hash() != first


def test_prompt_hash_follows_the_options(monkeypatch: pytest.MonkeyPatch) -> None:
    first = prompt_hash()
    monkeypatch.setattr(run_eval, "RANK_OPTIONS", {"reasoning_effort": "medium"})
    assert prompt_hash() != first


def test_arguments() -> None:
    args = run_eval._parse_args([])
    assert (args.repeat, args.noise_check, args.no_save, args.model) == (1, False, False, None)
    with pytest.raises(SystemExit):
        run_eval._parse_args(["--repeat", "0"])
