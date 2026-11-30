"""db/signals.dedupe_key: one key per event, per kind (pure; no database)."""

import pytest

from jobagent.db.signals import KINDS, SignalError, dedupe_key


def test_key_per_kind() -> None:
    assert dedupe_key("new_batch", batch="W26") == "W26"
    assert dedupe_key("first_eng_post", job_id="abc-123") == "abc-123"
    assert dedupe_key("new_role", job_id=" 42 ") == "42"
    assert dedupe_key("team_growth", new_size=20) == "to:20"
    assert dedupe_key("funding", url="https://example.com/seed") == "https://example.com/seed"
    assert dedupe_key("launch", url="https://example.com/launch") == "https://example.com/launch"


def test_team_growth_key_is_the_size_reached_not_the_step() -> None:
    # 12 -> 20 seen on two different days: the same key; reaching 30 later: a new one
    assert dedupe_key("team_growth", new_size=20) == dedupe_key("team_growth", new_size=20)
    assert dedupe_key("team_growth", new_size=30) != dedupe_key("team_growth", new_size=20)


@pytest.mark.parametrize(
    ("kind", "missing"),
    [
        ("new_batch", "batch"),
        ("first_eng_post", "job_id"),
        ("new_role", "job_id"),
        ("team_growth", "new_size"),
        ("funding", "url"),
        ("launch", "url"),
    ],
)
def test_a_missing_input_raises(kind: str, missing: str) -> None:
    with pytest.raises(SignalError, match=missing):
        dedupe_key(kind)


def test_blank_and_bad_inputs_raise() -> None:
    with pytest.raises(SignalError):
        dedupe_key("new_batch", batch="  ")
    with pytest.raises(SignalError):
        dedupe_key("team_growth", new_size=0)
    with pytest.raises(SignalError, match="unknown signal kind"):
        dedupe_key("blog", url="https://example.com")


def test_kinds_match_the_database_check() -> None:
    assert KINDS == ("new_batch", "first_eng_post", "team_growth", "new_role", "funding", "launch")
