"""python -m jobagent.jobs.suggest (--show, --estimate) and the suggest step of the twice-daily run
(no database)."""

from typing import Any

import pytest

from jobagent.core.llm import LlmLedger
from jobagent.core.settings import Settings
from jobagent.db.suggest import TodaySuggestion
from jobagent.jobs import run as run_job
from jobagent.jobs import suggest as cli
from jobagent.pipeline.profile import ProfileSync
from jobagent.pipeline.profile_schema import CandidateProfile
from jobagent.pipeline.suggest import DayEstimate, SuggestReport, SuggestRun
from tests.llm_fakes import WordTokenizer

PRIVATE_WHY = "PRIVATE-WHY-YOU"
PRIVATE_ANGLE = "PRIVATE-ANGLE"


def row(oid: int = 1, final: float = 77.5, status: str = "suggested") -> TodaySuggestion:
    score = {
        "final": final,
        "fit": 82,
        "signal": 0.9,
        "stage": 0.91,
        "openness": 1.0,
        "roles": 0.7,
        "why_you": PRIVATE_WHY,
        "angle": PRIVATE_ANGLE,
    }
    return TodaySuggestion(oid, status, "acme", "Acme", "payments", score)


def test_needs_a_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--show"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_a_mode_is_required_and_only_one() -> None:
    with pytest.raises(SystemExit):
        cli.main([])
    with pytest.raises(SystemExit):
        cli.main(["--show", "--estimate"])


def test_show_locally_prints_parts_why_and_angle() -> None:
    text = cli.format_show([row(), row(2, 60.0, "drafted")], "2026-12-19", with_names=True)
    assert text.splitlines()[0] == "suggestions for 2026-12-19 (IST): 2 of 5 (drafted 1, suggested 1)"
    assert "Acme (acme) [payments] suggested: final 77.5 = fit 82 | signal 0.9 stage 0.91" in text
    assert PRIVATE_WHY in text
    assert PRIVATE_ANGLE in text


def test_show_under_ci_prints_counts_only() -> None:
    text = cli.format_show([row()], "2026-12-19", with_names=False)
    assert text == "suggestions for 2026-12-19 (IST): 1 of 5 (suggested 1)"
    assert cli.format_show([], "2026-12-19", with_names=False) == "suggestions for 2026-12-19 (IST): 0 of 5"


def test_estimate_summary_is_counts_only() -> None:
    estimate = DayEstimate(520, 4, 30, 1104, 36_680, 32_016, 15_000, 0.0734)
    text = estimate.summary("gpt-5.4-mini")
    assert "520 candidates, 4 with a fresh signal; 30 LLM calls at most a day" in text
    assert "static prefix 1,104 tokens; 36,680 in (32,016 cacheable) / ~15,000 out" in text
    assert text.endswith("gpt-5.4-mini: $0.0734 a day")
    assert DayEstimate(1, 0, 1, 1, 1, 0, 1, None).summary("x").endswith("x: unknown (no price) a day")


def test_estimate_needs_rank_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:1/db")
    monkeypatch.setattr(cli, "make_engine", lambda url: FakeEngine())
    monkeypatch.setattr(cli, "Session", lambda engine: FakeSessionContext())
    assert cli.main(["--estimate"]) == 2
    assert "RANK_MODEL is not set" in capsys.readouterr().err


class FakeEngine:
    def dispose(self) -> None:
        pass


class FakeSessionContext:
    def __enter__(self) -> object:
        return object()

    def __exit__(self, *args: object) -> None:
        pass


# --- the run step --------------------------------------------------------------------------------


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def commit(self) -> None:
        self.calls.append("commit")

    def rollback(self) -> None:
        self.calls.append("rollback")


PROFILE = ProfileSync(
    1,
    False,
    None,
    CandidateProfile(
        years_experience=4,
        seniority="mid",
        primary_stack=["Python"],
        secondary_skills=[],
        domains=[],
        notable_projects=[],
        target_titles=["Backend Engineer"],
        roles=[],
    ),
    (),
    "e" * 64,
)


async def step(session: FakeSession) -> str:
    return await run_job.suggest_step(
        session,  # type: ignore[arg-type]
        client=None,  # type: ignore[arg-type]
        profile=PROFILE,
        settings=Settings(rank_model="gpt-5.4-mini"),
        tokenizer=WordTokenizer(),
        run_id=1,
        rank_ledger=LlmLedger(),
    )


async def test_run_step_commits_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(session: Any, **kwargs: Any) -> SuggestRun:
        assert kwargs["token_budget"] == 100_000
        assert kwargs["model"] == "gpt-5.4-mini"
        return SuggestRun(SuggestReport(reused=True, picks=5), (1, 2, 3, 4, 5))

    monkeypatch.setattr(run_job, "suggest_today", fake)
    session = FakeSession()
    assert await step(session) == "suggest: 5 of 5 (reused today's)"
    assert session.calls == ["commit"]


async def test_run_step_failure_is_a_note_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    async def bug(session: Any, **kwargs: Any) -> SuggestRun:
        raise KeyError(PRIVATE_WHY)

    monkeypatch.setattr(run_job, "suggest_today", bug)
    session = FakeSession()
    note = await step(session)
    assert note == "suggest: failed (KeyError)"
    assert PRIVATE_WHY not in note
    assert session.calls == ["rollback"]


async def test_the_budget_setting_is_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake(session: Any, **kwargs: Any) -> SuggestRun:
        seen.update(kwargs)
        return SuggestRun(SuggestReport(), ())

    monkeypatch.setattr(run_job, "suggest_today", fake)
    await run_job.suggest_step(
        FakeSession(),  # type: ignore[arg-type]
        client=None,  # type: ignore[arg-type]
        profile=PROFILE,
        settings=Settings(rank_model="m", suggest_token_budget=5_000),
        tokenizer=WordTokenizer(),
        run_id=1,
        rank_ledger=LlmLedger(),
    )
    assert seen["token_budget"] == 5_000
