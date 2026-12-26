"""pipeline/signals rules without a database: growth, latest batches, engineering titles, the report."""

from collections import Counter
from datetime import date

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


@pytest.mark.parametrize(
    ("today", "latest"),
    [(date(2026, 12, 31), ["F26", "S26"]), (date(2027, 1, 1), ["W27", "F26"])],
)
def test_latest_batches_are_the_two_newest_that_have_started(today: date, latest: list[str]) -> None:
    codes = {"S26", "F26", "W27", "X27", "S27", "S23", "X25", "Unspecified"}  # three future batches in 2026
    assert [b.code for b in latest_batches(codes, today)] == latest


def test_latest_batches_with_fewer_than_two() -> None:
    today = date(2026, 12, 31)
    assert [b.code for b in latest_batches({"S24", "W27"}, today)] == ["S24"]
    assert latest_batches({"W27"}, today) == latest_batches(set(), today) == []


@pytest.mark.parametrize(
    ("title", "engineering"),
    [
        ("Founding Engineer", True),
        ("Backend Engineer, Primitives", True),
        ("Senior Software Engineer - Full-Stack", True),
        ("AI/ML Engineer", True),
        ("ML Engineer", False),  # not a role I apply for (shared with the filter)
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
