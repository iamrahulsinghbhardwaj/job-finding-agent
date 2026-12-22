"""python -m jobagent.jobs.suggest (--show, --estimate) and the suggest step of the twice-daily run
(no database)."""

from datetime import UTC, datetime
from typing import Any

import pytest

from jobagent.core.llm import LlmLedger
from jobagent.core.settings import Settings
from jobagent.db.suggest import CachedFit, CandidateCompany, TodaySuggestion
from jobagent.jobs import run as run_job
from jobagent.jobs import suggest as cli
from jobagent.pipeline.profile import ProfileSync
from jobagent.pipeline.profile_schema import CandidateProfile
from jobagent.pipeline.suggest import (
    Candidate,
    DayEstimate,
    Preview,
    RuleParts,
    ShortlistItem,
    SuggestReport,
    SuggestRun,
)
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
    estimate = DayEstimate(544, 4, 544, 1104, 658_182, 599_472, 272_000, 1.3130)
    text = estimate.summary("gpt-5.4-mini")
    assert "544 candidates, 4 with a fresh signal; 544 need a fit (one LLM call each)" in text
    assert "static prefix 1,104 tokens; 658,182 in (599,472 cacheable) / ~272,000 out" in text
    assert text.endswith("gpt-5.4-mini: $1.3130")
    assert DayEstimate(1, 0, 1, 1, 1, 0, 1, None).summary("x").endswith("x: unknown (no price)")


@pytest.mark.parametrize(
    "argv",
    [["--show", "--dry-run"], ["--preview", "--dry-run"], ["--score-all", "--max-tokens", "0"]],
)
def test_bad_flag_combinations_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(argv)


def test_clear_lines() -> None:
    assert cli.format_clear(7, dry_run=True) == (
        "clear-unshown (dry run): 7 untouched, never-shown suggestions would be removed"
    )
    assert cli.format_clear(7, dry_run=False) == "clear-unshown: removed 7 untouched, never-shown suggestions"


def preview_result() -> Preview:
    company = CandidateCompany(1, "acme", "Acme", "payments", "Ledgers", 20, "F26", ())
    item = ShortlistItem(company, RuleParts(0.9, 0.8, 1.0, 0.7), (), ("Backend Engineer",))
    fit = CachedFit(1, "e" * 64, "m", 81, PRIVATE_WHY, PRIVATE_ANGLE, 0, datetime(2026, 12, 22, tzinfo=UTC))
    return Preview([Candidate(item, fit, 80.25)], candidates=544, with_fit=430, excluded_no_sponsorship=113)


def test_preview_locally_shows_parts_why_and_angle() -> None:
    text = cli.format_preview(preview_result(), with_names=True)
    lines = text.splitlines()
    assert lines[0] == (
        "preview: top 1 of 430 candidates with a valid fit (544 candidates, 113 excluded: no sponsorship); "
        "nothing written"
    )
    assert lines[1] == (
        " 1. Acme (acme) [payments] final 80.25 = fit 81 | signal 0.9 stage 0.8 openness 1.0 roles 0.7"
    )
    assert PRIVATE_WHY in text
    assert PRIVATE_ANGLE in text


def test_preview_under_ci_prints_counts_only() -> None:
    text = cli.format_preview(preview_result(), with_names=False)
    assert "Acme" not in text
    assert PRIVATE_WHY not in text
    assert text.startswith("preview: top 1 of 430")


@pytest.mark.parametrize(
    "argv", [["--score-all"], ["--score-all", "--dry-run"], ["--preview"], ["--estimate"]]
)
def test_llm_modes_refuse_before_migration_0016(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:1/db")
    monkeypatch.setenv("RANK_MODEL", "gpt-5.4-mini")
    monkeypatch.setattr(cli, "make_engine", lambda url: FakeEngine())
    monkeypatch.setattr(cli, "Session", lambda engine: FakeSessionContext())
    monkeypatch.setattr(cli.store, "has_prompt_hash", lambda session: False)
    assert cli.main(argv) == 1
    assert "apply migration 0016 first" in capsys.readouterr().err


def test_estimate_needs_rank_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:1/db")
    monkeypatch.setattr(cli, "make_engine", lambda url: FakeEngine())
    monkeypatch.setattr(cli, "Session", lambda engine: FakeSessionContext())
    monkeypatch.setattr(cli.store, "has_prompt_hash", lambda session: True)
    assert cli.main(["--estimate"]) == 2
    assert "RANK_MODEL is not set" in capsys.readouterr().err


class FakeEngine:
    def dispose(self) -> None:
        pass


class FakeSessionContext:
    def __enter__(self) -> object:
        return FakeSession()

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
        settings=Settings(rank_model="gpt-5.4-mini", suggest_enabled=True),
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
        settings=Settings(rank_model="m", suggest_token_budget=5_000, suggest_enabled=True),
        tokenizer=WordTokenizer(),
        run_id=1,
        rank_ledger=LlmLedger(),
    )
    assert seen["token_budget"] == 5_000


@pytest.mark.parametrize("enabled", [None, False])
async def test_suggestions_are_off_unless_enabled(
    monkeypatch: pytest.MonkeyPatch, enabled: bool | None
) -> None:
    async def never(session: Any, **kwargs: Any) -> SuggestRun:
        raise AssertionError("the suggester must not run")

    monkeypatch.setattr(run_job, "suggest_today", never)
    session = FakeSession()
    note = await run_job.suggest_step(
        session,  # type: ignore[arg-type]
        client=None,  # type: ignore[arg-type]
        profile=PROFILE,
        settings=Settings(rank_model="m", suggest_enabled=enabled),
        tokenizer=WordTokenizer(),
        run_id=1,
        rank_ledger=LlmLedger(),
    )
    assert note == "suggest: disabled (SUGGEST_ENABLED is off)"
    assert session.calls == []


def test_the_enabled_setting_reads_true_and_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUGGEST_ENABLED", "true")
    assert Settings().suggest_enabled is True
    monkeypatch.setenv("SUGGEST_ENABLED", "false")
    assert Settings().suggest_enabled is False
    monkeypatch.setenv("SUGGEST_ENABLED", "")
    assert Settings().suggest_enabled is None  # an empty repo variable: off
