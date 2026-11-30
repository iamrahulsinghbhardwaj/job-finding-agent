"""crawl.describe_error: what reaches dead_letter. Never the data an exception may quote."""

from datetime import UTC, datetime

import pytest
from pydantic import HttpUrl, ValidationError

from jobagent.core.http import BlockedError, FetchError
from jobagent.core.models import RawJob
from jobagent.pipeline.crawl import describe_error

SECRET = "Staff Engineer, Very Secret Team"


def validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        RawJob(
            source_job_id="",  # invalid: empty
            company_slug="acme",
            title=SECRET,
            location_raw="x",
            url=HttpUrl("https://example.com/1"),
            posted_at=datetime(2026, 11, 1, tzinfo=UTC),
            raw={},
            min_yoe=99,  # invalid: > 50
        )
    return caught.value


def test_validation_error_keeps_type_and_field_names_only() -> None:
    error = validation_error()
    assert "99" in str(error)  # pydantic's own message quotes the bad value
    assert describe_error(error) == "ValidationError: invalid min_yoe, source_job_id"


def test_any_other_exception_keeps_only_its_type() -> None:
    assert describe_error(RuntimeError(f"bad row: {SECRET}")) == "RuntimeError"
    assert describe_error(KeyError(SECRET)) == "KeyError"


def test_fetch_errors_keep_their_host_and_status_message() -> None:
    assert describe_error(FetchError("HTTP 500 from boards.example.com", host="boards.example.com")) == (
        "FetchError: HTTP 500 from boards.example.com"
    )
    assert (
        describe_error(BlockedError("HTTP 403 from x", host="x", status=403))
        == "BlockedError: HTTP 403 from x"
    )


def test_timeout() -> None:
    assert describe_error(TimeoutError()) == "TimeoutError: source took too long"
