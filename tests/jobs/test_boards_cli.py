"""python -m jobagent.jobs.boards, and the board step of the twice-daily run (no database needed)."""

from pathlib import Path
from typing import Any

import pytest

from jobagent.core.http import PoliteClient
from jobagent.core.models import BoardDetectConfig, Company, Platform, Tier
from jobagent.jobs import boards as boards_cli
from jobagent.jobs.run import BoardStep, _board_step, board_step
from jobagent.pipeline.board_detect import BoardRef, DetectReport, board_url

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = str(REPO_ROOT / "companies.yaml")
CONFIG = BoardDetectConfig()


@pytest.mark.parametrize("flag", ["--dry-run", "--apply"])
def test_needs_a_database(flag: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert boards_cli.main([flag, "--path", REGISTRY]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_a_mode_is_required_and_limit_is_not_negative() -> None:
    with pytest.raises(SystemExit):
        boards_cli.main(["--path", REGISTRY])
    with pytest.raises(SystemExit):
        boards_cli.main(["--dry-run", "--apply", "--path", REGISTRY])
    with pytest.raises(SystemExit):
        boards_cli.main(["--dry-run", "--limit", "-1", "--path", REGISTRY])


def test_no_board_detect_block_is_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text("companies: []\n")
    assert boards_cli.main(["--dry-run", "--path", str(path)]) == 1
    assert "board detection is off" in capsys.readouterr().err


def test_report_is_counts_only() -> None:
    report = DetectReport(checked=3, waiting=7)
    report.outcomes.update({"found": 1, "not_found": 2})
    report.reasons.update({"token": 1, "no_board": 2})
    report.boards.update({"ashby": 1})
    assert boards_cli.format_report(report, applied=False).splitlines() == [
        "outcomes: found 1, not_found 2",
        "reasons: no_board 2, token 1",
        "boards: ashby 1",
        "boards: checked 3 (1 found, 2 not_found); would save ashby 1; 7 waiting; 0 not started",
    ]


# --- the board step of jobs.run ----------------------------------------------------------------


def company(slug: str) -> Company:
    return Company(
        slug=slug, name=slug, tier=Tier.T1, india_presence=True, europe_presence=False, us_transfer_path=False
    )


def test_run_step_skips_dry_and_partial_runs() -> None:
    companies = [company("stripe")]
    full = board_step(CONFIG, companies, dry_run=False, partial=False)
    assert (full.skip, full.registry_slugs) == (None, frozenset({"stripe"}))
    assert (board_step(CONFIG, companies, dry_run=True, partial=False).skip or "").startswith(
        "boards: skipped (dry"
    )
    assert (
        board_step(CONFIG, companies, dry_run=False, partial=True).skip == "boards: skipped (--company run)"
    )


class BrokenSession:
    rolled_back = False

    def execute(self, *_: Any, **__: Any) -> Any:
        raise RuntimeError("database down")

    def rollback(self) -> None:
        self.rolled_back = True


async def test_run_step_failure_is_a_note_not_a_crash() -> None:
    session: Any = BrokenSession()
    async with PoliteClient(min_delay=0) as http:
        note = await _board_step(session, http, BoardStep(CONFIG, frozenset()))
        off = await _board_step(session, http, BoardStep(None, frozenset()))
        assert await _board_step(session, http, None) is None
    assert (note, session.rolled_back) == ("boards: failed: RuntimeError", True)
    assert off == "boards: off (no board_detect in companies.yaml)"


def test_found_boards_are_listed_locally_only(monkeypatch: pytest.MonkeyPatch) -> None:
    report = DetectReport()
    report.found += [
        ("Acme", BoardRef(Platform.ASHBY, "acme")),
        ("Zeta", BoardRef(Platform.GREENHOUSE, "zeta")),
    ]
    assert boards_cli.format_found(report).splitlines() == [
        "found boards:",
        "  Acme: https://jobs.ashbyhq.com/acme",
        "  Zeta: https://job-boards.greenhouse.io/zeta",
    ]
    assert boards_cli.format_found(DetectReport()) == "found boards:\n  -"
    monkeypatch.setenv("CI", "true")
    with pytest.raises(RuntimeError, match="locally only"):
        boards_cli.format_found(report)


def test_board_urls() -> None:
    assert board_url(BoardRef(Platform.LEVER, "palantir")) == "https://jobs.lever.co/palantir"
