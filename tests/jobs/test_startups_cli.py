"""python -m jobagent.jobs.startups, and the startup-board step of the twice-daily run (no database)."""

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from jobagent.core.models import BoardDetectConfig, Company, Tier
from jobagent.jobs import startups as startups_cli
from jobagent.jobs.run import StartupStep, _startup_crawl, format_filter, startup_step
from jobagent.pipeline.filter import FilterReport

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = str(REPO_ROOT / "companies.yaml")


def test_needs_a_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert startups_cli.main(["--dry-run", "--path", REGISTRY]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_dry_run_is_required_and_limit_is_not_negative() -> None:
    with pytest.raises(SystemExit):
        startups_cli.main(["--path", REGISTRY])
    with pytest.raises(SystemExit):
        startups_cli.main(["--dry-run", "--limit", "-1", "--path", REGISTRY])


def company(slug: str) -> Company:
    return Company(
        slug=slug, name=slug, tier=Tier.T1, india_presence=True, europe_presence=False, us_transfer_path=False
    )


def test_run_step_skips_dry_and_partial_runs_and_takes_retry_days() -> None:
    companies = [company("stripe")]
    full = startup_step(BoardDetectConfig(retry_days=12), companies, dry_run=False, partial=False)
    assert (full.skip, full.registry_slugs, full.retry_days, full.limit) == (
        None,
        frozenset({"stripe"}),
        12,
        150,
    )
    assert startup_step(None, companies, dry_run=False, partial=False).retry_days == 30
    dry = startup_step(None, companies, dry_run=True, partial=False).skip
    assert dry == "startup boards: skipped (dry run; see python -m jobagent.jobs.startups)"
    partial = startup_step(None, companies, dry_run=False, partial=True).skip
    assert partial == "startup boards: skipped (--company run)"


class BrokenSession:
    rolled_back = False

    def execute(self, *_: Any, **__: Any) -> Any:
        raise RuntimeError("no such column")

    def rollback(self) -> None:
        self.rolled_back = True


def test_loading_boards_failing_is_a_note_not_a_crash() -> None:
    session: Any = BrokenSession()
    crawl, note = _startup_crawl(session, StartupStep(frozenset(), 30))
    assert (crawl, note, session.rolled_back) == (None, "startup boards: failed: RuntimeError", True)
    assert _startup_crawl(session, None) == (None, None)
    assert _startup_crawl(session, StartupStep(frozenset(), 30, skip="skipped")) == (None, "skipped")


def test_filter_table_folds_startup_companies_into_one_row() -> None:
    report = FilterReport()
    report.before.update({"stripe": 10, "acme": 4, "globex": 2})
    report.after.update({"stripe": 3, "acme": 2, "globex": 1})
    out = format_filter(report, Counter({"acme": 1, "globex": 1}), frozenset({"acme", "globex"}))
    assert "stripe" in out
    assert "acme" not in out
    assert "globex" not in out
    assert "startup boards (2)  6     3       2" in out
