"""Ranking metrics over one ranking of labelled jobs. Pure functions, no I/O.

`ranking` is the job keys best first; `labels` maps a key to its grade: 2 = would apply,
1 = maybe, 0 = no (a key missing from `labels` counts as 0). Only the keys in `ranking` count.

- Precision@k: share of the top k that are relevant (divided by k, even when the ranking is shorter).
- Recall@k: share of all relevant jobs in the ranking that made the top k.
- MRR: 1 / position of the first relevant job. One ranking, so it is that ranking's reciprocal rank.
- nDCG@k: graded. Gain 2^grade - 1, discounted by log2(position + 1), divided by the same sum for
  the ideal order of the same grades.

"Relevant" means grade >= `threshold` (default 2: "would apply"; "maybe" counts only in nDCG).
A metric with no answer (no relevant job at all) is None, never a misleading 0.
"""

import math
from collections.abc import Hashable, Mapping, Sequence
from typing import Any

WOULD_APPLY = 2
METRICS = ("precision@10", "recall@20", "mrr", "ndcg@10")


def rank_order[K: Hashable](scores: Mapping[K, float]) -> list[K]:
    """Keys by score, best first; equal scores in key order, so the same scores give the same ranking.
    Keys must be sortable among themselves (strings, or tuples of strings)."""

    def order(key: K) -> tuple[float, Any]:
        return (-scores[key], key)

    return sorted(scores, key=order)


def _relevant[K: Hashable](ranking: Sequence[K], labels: Mapping[K, int], threshold: int) -> list[bool]:
    return [labels.get(key, 0) >= threshold for key in ranking]


def precision_at_k[K: Hashable](
    ranking: Sequence[K], labels: Mapping[K, int], k: int, threshold: int = WOULD_APPLY
) -> float:
    _check(k)
    return sum(_relevant(ranking[:k], labels, threshold)) / k


def recall_at_k[K: Hashable](
    ranking: Sequence[K], labels: Mapping[K, int], k: int, threshold: int = WOULD_APPLY
) -> float | None:
    _check(k)
    total = sum(_relevant(ranking, labels, threshold))
    if total == 0:
        return None
    return sum(_relevant(ranking[:k], labels, threshold)) / total


def mrr[K: Hashable](
    ranking: Sequence[K], labels: Mapping[K, int], threshold: int = WOULD_APPLY
) -> float | None:
    for position, relevant in enumerate(_relevant(ranking, labels, threshold), start=1):
        if relevant:
            return 1 / position
    return None


def dcg(grades: Sequence[int]) -> float:
    return sum((2**grade - 1) / math.log2(position + 1) for position, grade in enumerate(grades, start=1))


def ndcg_at_k[K: Hashable](ranking: Sequence[K], labels: Mapping[K, int], k: int) -> float | None:
    _check(k)
    grades = [labels.get(key, 0) for key in ranking]
    ideal = dcg(sorted(grades, reverse=True)[:k])
    if ideal == 0:
        return None
    return dcg(grades[:k]) / ideal


def all_metrics[K: Hashable](ranking: Sequence[K], labels: Mapping[K, int]) -> dict[str, float | None]:
    """The four reported metrics, keyed as in METRICS."""
    return {
        "precision@10": precision_at_k(ranking, labels, 10),
        "recall@20": recall_at_k(ranking, labels, 20),
        "mrr": mrr(ranking, labels),
        "ndcg@10": ndcg_at_k(ranking, labels, 10),
    }


def _check(k: int) -> None:
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
