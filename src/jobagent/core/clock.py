"""Timezone-aware UTC time. Every datetime the code stores or compares is aware; naive ones are
refused, because Postgres timestamptz would silently read them as the server's local time."""

from datetime import UTC, datetime


class NaiveDatetimeError(ValueError):
    """A datetime without a timezone was passed where an aware UTC one is required."""


def now_utc() -> datetime:
    return datetime.now(UTC)


def aware(value: datetime, name: str = "datetime") -> datetime:
    """`value` converted to UTC; raises NaiveDatetimeError when it has no timezone."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise NaiveDatetimeError(f"{name} must be timezone-aware (UTC), got a naive datetime")
    return value.astimezone(UTC)
