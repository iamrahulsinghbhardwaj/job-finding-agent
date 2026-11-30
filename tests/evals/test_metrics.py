"""Metrics against examples worked out by hand (the arithmetic is in each comment)."""

import math

import pytest

from evals.metrics import all_metrics, dcg, mrr, ndcg_at_k, precision_at_k, rank_order, recall_at_k

# a = would apply, b = no, c = maybe, d = would apply
LABELS = {"a": 2, "b": 0, "c": 1, "d": 2}
RANKING = ["a", "b", "c", "d"]


def test_precision_counts_would_apply_in_the_top_k_over_k() -> None:
    assert precision_at_k(RANKING, LABELS, 1) == 1.0  # a
    assert precision_at_k(RANKING, LABELS, 2) == 0.5  # a, b -> 1 of 2
    assert precision_at_k(RANKING, LABELS, 3) == pytest.approx(1 / 3)  # c is only "maybe"
    assert precision_at_k(RANKING, LABELS, 4) == 0.5  # a, d


def test_precision_divides_by_k_even_past_the_end() -> None:
    assert precision_at_k(RANKING, LABELS, 10) == 0.2  # 2 relevant / 10


def test_precision_threshold_1_counts_maybe() -> None:
    assert precision_at_k(RANKING, LABELS, 3, threshold=1) == pytest.approx(2 / 3)  # a, c


def test_recall_is_relevant_in_top_k_over_all_relevant() -> None:
    assert recall_at_k(RANKING, LABELS, 1) == 0.5  # a of {a, d}
    assert recall_at_k(RANKING, LABELS, 3) == 0.5
    assert recall_at_k(RANKING, LABELS, 4) == 1.0
    assert recall_at_k(RANKING, LABELS, 20) == 1.0


def test_mrr_is_one_over_the_first_relevant_position() -> None:
    assert mrr(RANKING, LABELS) == 1.0
    assert mrr(["b", "c", "a", "d"], LABELS) == pytest.approx(1 / 3)
    assert mrr(["b", "c", "a"], LABELS, threshold=1) == 0.5  # c counts at threshold 1


def test_dcg_by_hand() -> None:
    # grades 2, 0, 1: gains 3, 0, 1; discounts log2(2)=1, log2(3), log2(4)=2
    assert dcg([2, 0, 1]) == pytest.approx(3 / 1 + 0 + 1 / 2)


def test_ndcg_by_hand() -> None:
    # actual a b c d: gains 3, 0, 1, 3 -> 3/1 + 0/log2(3) + 1/2 + 3/log2(5) = 4.79203
    # ideal  a d c b: gains 3, 3, 1, 0 -> 3/1 + 3/log2(3) + 1/2 + 0          = 5.39279
    expected = (3 + 0.5 + 3 / math.log2(5)) / (3 + 3 / math.log2(3) + 0.5)
    assert ndcg_at_k(RANKING, LABELS, 4) == pytest.approx(expected)
    assert expected == pytest.approx(0.88860, abs=1e-5)


def test_ndcg_at_k_cuts_both_sides_at_k() -> None:
    # top 2 actual: a b -> 3; ideal top 2: 3 + 3/log2(3) = 4.89279
    assert ndcg_at_k(RANKING, LABELS, 2) == pytest.approx(3 / (3 + 3 / math.log2(3)))


def test_ideal_order_scores_one() -> None:
    assert ndcg_at_k(["a", "d", "c", "b"], LABELS, 10) == 1.0
    assert precision_at_k(["a", "d", "c", "b"], LABELS, 2) == 1.0


def test_no_relevant_jobs_gives_none_not_zero() -> None:
    labels = {"x": 0, "y": 0}
    assert recall_at_k(["x", "y"], labels, 20) is None
    assert mrr(["x", "y"], labels) is None
    assert ndcg_at_k(["x", "y"], labels, 10) is None
    assert precision_at_k(["x", "y"], labels, 10) == 0.0  # well defined: none of the top 10


def test_only_maybe_gives_ndcg_but_no_mrr() -> None:
    labels = {"x": 0, "y": 1}
    assert mrr(["x", "y"], labels) is None
    assert ndcg_at_k(["x", "y"], labels, 10) == pytest.approx(1 / math.log2(3))  # (1/log2 3) / 1


def test_unlabelled_keys_count_as_no() -> None:
    assert precision_at_k(["z", "a"], LABELS, 2) == 0.5


def test_k_below_one_is_an_error() -> None:
    with pytest.raises(ValueError, match="k must be"):
        precision_at_k(RANKING, LABELS, 0)


def test_rank_order_breaks_ties_by_key() -> None:
    assert rank_order({"b": 80.0, "a": 80.0, "c": 90.0, "d": 10.0}) == ["c", "a", "b", "d"]
    assert rank_order({("x", "2"): 50.0, ("x", "10"): 50.0}) == [("x", "10"), ("x", "2")]


def test_all_metrics_names_and_values() -> None:
    result = all_metrics(RANKING, LABELS)
    assert list(result) == ["precision@10", "recall@20", "mrr", "ndcg@10"]
    assert result["precision@10"] == 0.2
    assert result["recall@20"] == 1.0
    assert result["mrr"] == 1.0
    assert result["ndcg@10"] == pytest.approx(0.88860, abs=1e-5)
