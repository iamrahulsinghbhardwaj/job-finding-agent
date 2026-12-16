"""python -m jobagent.jobs.signals --show, and the signal step of the twice-daily run (no database)."""

from collections import Counter
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from jobagent.db.models import Signal
from jobagent.jobs import run as run_job
from jobagent.jobs import signals as signals_cli
from jobagent.pipeline.signals import SignalReport

DAY = datetime(2026, 12, 15, tzinfo=UTC)


def signal(kind: str, company_id: int, detail: str) -> Signal:
    return Signal(company_id=company_id, kind=kind, occurred_at=DAY, detail=detail, dedupe_key=detail)


SIGNALS = [
    signal("new_role", 1, "Founding Engineer"),
    signal("new_role", 2, "Backend Engineer"),
    signal("team_growth", 2, "10 -> 13"),
]
NAMES = {1: "Revion", 2: "Lapel"}


def test_needs_a_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert signals_cli.main(["--show"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_show_is_required_and_days_positive() -> None:
    with pytest.raises(SystemExit):
        signals_cli.main([])
    with pytest.raises(SystemExit):
        signals_cli.main(["--show", "--days", "0"])


def test_counts_by_kind_only_without_names() -> None:
    out = signals_cli.format_signals(SIGNALS, NAMES, 14, with_names=False)
    assert out == "signals in the last 14 days: 3 (new_role 2, team_growth 1)"
    assert "Revion" not in out
    assert "Founding" not in out


def test_names_and_details_locally() -> None:
    out = signals_cli.format_signals(SIGNALS, NAMES, 14, with_names=True)
    assert out.splitlines() == [
        "signals in the last 14 days: 3 (new_role 2, team_growth 1)",
        "new_role (2)",
        "  2026-12-15  Revion  Founding Engineer",
        "  2026-12-15  Lapel  Backend Engineer",
        "team_growth (1)",
        "  2026-12-15  Lapel  10 -> 13",
    ]


def test_nothing_found() -> None:
    assert signals_cli.format_signals([], {}, 14, with_names=True) == "signals in the last 14 days: 0"


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def commit(self) -> None:
        self.calls.append("commit")

    def rollback(self) -> None:
        self.calls.append("rollback")


def test_run_step_commits_and_reports_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        run_job, "detect_signals", lambda session, now: SignalReport(Counter({"new_role": 2}))
    )
    session = FakeSession()
    assert run_job.signals_step(session) == "signals: 2 new (new_role 2)"  # type: ignore[arg-type]
    assert session.calls == ["commit"]


def test_run_step_failure_is_a_note_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(session: Any, now: Any) -> SignalReport:
        raise OperationalError("SELECT 1", {}, Exception("secret detail"))

    monkeypatch.setattr(run_job, "detect_signals", boom)
    session = FakeSession()
    assert run_job.signals_step(session) == "signals: failed (OperationalError)"  # type: ignore[arg-type]
    assert session.calls == ["rollback"]


def test_run_step_any_error_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    def bug(session: Any, now: Any) -> SignalReport:
        raise KeyError("secret detail")

    monkeypatch.setattr(run_job, "detect_signals", bug)
    session = FakeSession()
    assert run_job.signals_step(session) == "signals: failed (KeyError)"  # type: ignore[arg-type]
    assert session.calls == ["rollback"]
