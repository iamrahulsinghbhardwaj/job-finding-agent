"""core/clock: aware UTC datetimes only."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from jobagent.core.clock import NaiveDatetimeError, aware, now_utc


def test_now_is_aware_utc() -> None:
    assert now_utc().tzinfo is UTC


def test_aware_converts_other_zones_to_utc() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    assert aware(datetime(2026, 12, 1, 8, 0, tzinfo=ist)) == datetime(2026, 12, 1, 2, 30, tzinfo=UTC)
    assert aware(datetime(2026, 12, 1, 8, 0, tzinfo=ist)).tzinfo is UTC


def test_naive_is_refused_with_its_name() -> None:
    with pytest.raises(NaiveDatetimeError, match="now must be timezone-aware"):
        aware(datetime(2026, 12, 1, 8, 0), "now")
