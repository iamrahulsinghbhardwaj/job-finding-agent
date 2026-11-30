"""core/ci: detecting CI, and refusing to print private details there."""

import pytest

from jobagent.core.ci import in_ci, refuse_in_ci


@pytest.mark.parametrize(
    ("value", "expected"), [("true", True), ("TRUE", True), ("false", False), ("", False)]
)
def test_in_ci(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv("CI", value)
    assert in_ci() is expected


def test_refuse_in_ci_says_why_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CI", "true")
    assert refuse_in_ci("tool") is True
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "tool prints private details" in captured.err


def test_no_refusal_outside_ci(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("CI", raising=False)
    assert refuse_in_ci("tool") is False
    assert capsys.readouterr().err == ""
