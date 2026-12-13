"""python -m jobagent.jobs.yc, and the YC step of the twice-daily run (no database needed)."""

from datetime import UTC, datetime, time
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import respx

from jobagent.core.http import PoliteClient
from jobagent.core.models import Company, Tier
from jobagent.jobs import yc as yc_cli
from jobagent.jobs.run import YcStep, _yc_step, yc_step
from tests.ingest.test_yc_directory import BY_BATCH, CONFIG, TODAY, index_responder, mock_site

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = str(REPO_ROOT / "companies.yaml")


@pytest.fixture(autouse=True)
def no_delay_fixed_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(yc_cli, "PoliteClient", partial(PoliteClient, min_delay=0))
    monkeypatch.setattr(yc_cli, "now_utc", lambda: datetime.combine(TODAY, time(9), tzinfo=UTC))


def test_dry_run_without_a_database_prints_counts(capsys: pytest.CaptureFixture[str]) -> None:
    with respx.mock() as mock:
        mock_site(mock, index_responder(BY_BATCH, []))
        assert yc_cli.main(["--dry-run", "--path", REGISTRY]) == 0
    out = capsys.readouterr().out
    assert "counting only, no outcome preview" in out
    assert "relaxed batches: S26, F26, W27, S27" in out
    assert "strict batches:  W23, S23, W24" in out
    assert "by batch: F26 1, W24 1, W27 1" in out
    assert "by region: europe 1, india 2" in out
    assert "skipped: duplicate 1, not_hiring 1, team_size 1, unusable 1" in out
    assert "outcomes: -" in out
    assert "yc: ok, 3 companies from 3 batches (no changes), 18 requests" in out
    assert "Steady" not in out


def test_dry_run_reports_a_block_and_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock_site(mock, index_responder({}, []), robots="User-agent: *\nDisallow: /")
        assert yc_cli.main(["--dry-run", "--path", REGISTRY]) == 1
    assert "yc: blocked" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--apply", "--unblock"])
def test_writes_need_a_database(flag: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert yc_cli.main([flag, "--path", REGISTRY]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_a_mode_is_required() -> None:
    with pytest.raises(SystemExit):
        yc_cli.main(["--path", REGISTRY])
    with pytest.raises(SystemExit):
        yc_cli.main(["--dry-run", "--apply", "--path", REGISTRY])


def test_no_directories_block_is_off(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text("companies: []\n")
    assert yc_cli.main(["--dry-run", "--path", str(path)]) == 1
    assert "YC ingestion is off" in capsys.readouterr().err


# --- the YC step of jobs.run -------------------------------------------------------------------


def company(slug: str) -> Company:
    return Company(
        slug=slug, name=slug, tier=Tier.T1, india_presence=True, europe_presence=False, us_transfer_path=False
    )


def test_run_step_skips_dry_and_partial_runs_but_protects_every_registry_slug() -> None:
    companies = [company("stripe"), company("amazon")]
    full = yc_step(CONFIG, companies, dry_run=False, partial=False)
    assert (full.skip, full.registry_slugs) == (None, frozenset({"stripe", "amazon"}))
    assert (yc_step(CONFIG, companies, dry_run=True, partial=False).skip or "").startswith("yc: skipped (dry")
    assert yc_step(CONFIG, companies, dry_run=False, partial=True).skip == "yc: skipped (--company run)"


class BrokenSession:
    rolled_back = False

    def execute(self, *_: Any, **__: Any) -> Any:
        raise RuntimeError("database down")

    def rollback(self) -> None:
        self.rolled_back = True


async def test_run_step_failure_is_a_note_not_a_crash() -> None:
    session: Any = BrokenSession()
    async with PoliteClient(min_delay=0) as http:
        note = await _yc_step(session, http, YcStep(CONFIG, frozenset()))
        assert await _yc_step(session, http, None) is None
        skipped = await _yc_step(session, http, YcStep(CONFIG, frozenset(), skip="yc: skipped (x)"))
    assert (note, session.rolled_back, skipped) == ("yc: failed: RuntimeError", True, "yc: skipped (x)")
