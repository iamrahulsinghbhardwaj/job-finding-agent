"""pipeline/signals rules without a database: growth, latest batches, engineering titles, the report."""

from collections import Counter

import pytest

from jobagent.pipeline.signals import SignalReport, grew, is_engineering, latest_batches


@pytest.mark.parametrize(
    ("before", "now", "fires"),
    [
        (10, 12, False),  # +20% but only +2 people
        (10, 13, True),  # +30% and +3 people
        (10, 11, False),
        (15, 18, True),  # exactly +20% and +3
        (20, 23, False),  # +3 people but only +15%
        (50, 59, False),  # +18%
        (50, 60, True),
        (10, 10, False),
        (12, 9, False),  # shrank
        (0, 5, False),  # no usable baseline
    ],
)
def test_team_growth_needs_20_percent_and_3_people(before: int, now: int, fires: bool) -> None:
    assert grew(before, now) is fires


def test_latest_batches_are_the_two_newest_by_start() -> None:
    codes = {"S26", "F26", "W27", "S23", "X25", "Unspecified"}
    assert [b.code for b in latest_batches(codes)] == ["W27", "F26"]
    assert [b.code for b in latest_batches({"S24"})] == ["S24"]
    assert latest_batches(set()) == []


@pytest.mark.parametrize(
    ("title", "engineering"),
    [
        ("Founding Engineer", True),
        ("Backend Engineer, Primitives", True),
        ("Senior Software Engineer - Full-Stack", True),
        ("ML Engineer", True),
        ("Senior Optomechanical Engineer", False),  # hardware discipline (shared with the filter)
        ("Mechatronics Engineer", False),
        ("Founding Product Growth Engineer", True),
        ("Smart Contract Developer", True),  # "smart contract" never excludes
        ("Account Executive", False),  # no engineering word
        ("Engineering Manager", False),  # an excluded word (manager)
        ("Software Engineer Intern", False),
        ("Backend Engineer (Contractor)", False),
    ],
)
def test_engineering_is_the_filters_title_rule(title: str, engineering: bool) -> None:
    assert is_engineering(title) is engineering


def test_report_counts_only() -> None:
    assert SignalReport().summary() == "signals: 0 new"
    report = SignalReport(Counter({"new_role": 2, "new_batch": 1}))
    assert report.summary() == "signals: 3 new (new_batch 1, new_role 2)"
