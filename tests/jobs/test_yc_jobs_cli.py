"""python -m jobagent.jobs.yc_jobs, and the YC jobs step of the twice-daily run (no database)."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl

from jobagent.core.models import Company, Platform, RawJob, SourceConfig, Tier
from jobagent.db.yc_jobs import YcTarget
from jobagent.jobs import run as run_job
from jobagent.jobs import yc_jobs as cli
from jobagent.pipeline import yc_jobs as yc
from jobagent.pipeline.crawl import CrawledJob, CrawlResult
from jobagent.pipeline.dedupe import MergeReport
from jobagent.pipeline.normalize import normalize

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = str(REPO_ROOT / "companies.yaml")


def target(slug: str, board: bool = False) -> YcTarget:
    company = Company(
        slug=slug,
        name=slug.title(),
        tier=Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[SourceConfig(platform=Platform.YC, tenant=slug)],
    )
    return YcTarget(company, len(slug), board, None, None)


def raw(slug: str, job_id: str) -> RawJob:
    return RawJob(
        source_job_id=job_id,
        company_slug=slug,
        title="Founding Engineer",
        location_raw="London, UK",
        url=HttpUrl(f"https://www.ycombinator.com/companies/{slug}/jobs/{job_id}"),
        posted_at=None,
        raw={},
    )


def test_needs_a_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--dry-run", "--path", REGISTRY]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_dry_run_is_required_and_limit_is_not_negative() -> None:
    with pytest.raises(SystemExit):
        cli.main(["--path", REGISTRY])
    with pytest.raises(SystemExit):
        cli.main(["--dry-run", "--limit", "-1", "--path", REGISTRY])


def preview() -> yc.YcFetch:
    return yc.YcFetch(
        [
            yc.YcFetched(target("acme"), yc.OK, [raw("acme", "1"), raw("acme", "2")]),
            yc.YcFetched(target("beta", board=True), yc.OK, []),
            yc.YcFetched(target("gone"), yc.GONE, error="FetchError: HTTP 404 from www.ycombinator.com"),
        ],
        yc.HOST_OK,
    )


def test_preview_lists_slugs_and_counts_locally() -> None:
    assert cli.format_preview(preview(), 334, with_names=True).splitlines() == [
        "  acme  (no board)  2 jobs",
        "  beta  (board)  0 jobs",
        "  gone  (no board)  gone: FetchError: HTTP 404 from www.ycombinator.com",
        "yc jobs (dry run): fetched 3 of 334 (gone 1, ok 2); 2 jobs",
    ]


def test_preview_under_ci_is_counts_only() -> None:
    assert cli.format_preview(preview(), 334, with_names=False) == (
        "yc jobs (dry run): fetched 3 of 334 (gone 1, ok 2); 2 jobs"
    )


def test_preview_reports_a_blocked_host() -> None:
    fetch = replace(preview(), host=yc.HOST_BLOCKED, error="BlockedError: HTTP 403 from www.ycombinator.com")
    assert cli.format_preview(fetch, 3, with_names=False).endswith(
        "; host blocked: BlockedError: HTTP 403 from www.ycombinator.com"
    )


def test_run_step_skips_dry_and_partial_runs() -> None:
    companies: list[Company] = []
    assert run_job.yc_jobs_step(companies, dry_run=False, partial=False).skip is None
    assert run_job.yc_jobs_step(companies, dry_run=False, partial=False).limit == yc.MAX_PAGES_PER_RUN
    assert "dry run" in (run_job.yc_jobs_step(companies, dry_run=True, partial=False).skip or "")
    assert "--company" in (run_job.yc_jobs_step(companies, dry_run=False, partial=True).skip or "")


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def commit(self) -> None:
        self.calls.append("commit")

    def rollback(self) -> None:
        self.calls.append("rollback")


def crawled(source: str, job_id: str, is_new: bool = True) -> CrawledJob:
    job = normalize(raw("acme", job_id), source=source)
    return CrawledJob(job, is_new=is_new)


def test_merge_takes_yc_duplicates_out_and_new_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run's jobs after the merge: a merged YC row is gone, a board job that took an older YC row's
    first sight is no longer new, and neither id counts as new."""
    report = MergeReport(
        merged=1,
        not_new={11, 12},
        not_new_keys={("ashby:acme", "b1")},
        merged_keys={("yc:acme", "y1")},
    )
    monkeypatch.setattr(run_job, "merge_yc_duplicates", lambda session, run_id: report)
    result = CrawlResult(
        run_id=5,
        outcomes=[],
        new_job_ids=frozenset({11, 12, 13}),
        jobs=[crawled("ashby:acme", "b1"), crawled("yc:acme", "y1"), crawled("ashby:acme", "b2")],
    )
    session = FakeSession()
    out, companies, note = run_job._yc_jobs_store(session, result, None, None, "yc jobs: skipped")  # type: ignore[arg-type]
    assert session.calls == ["commit"]
    assert out.new_job_ids == {13}
    assert [(c.job.source, c.job.source_job_id, c.is_new) for c in out.jobs] == [
        ("ashby:acme", "b1", False),
        ("ashby:acme", "b2", True),
    ]
    assert companies == []
    assert note == "yc jobs: skipped"


def test_a_store_failure_is_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(session: Any, run_id: int) -> MergeReport:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(run_job, "merge_yc_duplicates", boom)
    result = CrawlResult(run_id=5, outcomes=[], new_job_ids=frozenset({1}))
    session = FakeSession()
    out, _, note = run_job._yc_jobs_store(session, result, None, None, None)  # type: ignore[arg-type]
    assert out is result
    assert note == "yc jobs: failed: RuntimeError"
    assert session.calls == ["rollback"]


def test_plan_failure_is_a_note() -> None:
    class Broken(FakeSession):
        def execute(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no column job.salary_min")

    session = Broken()
    plan, note = run_job._yc_jobs_plan(session, run_job.YcJobsStep(frozenset()))  # type: ignore[arg-type]
    assert plan is None
    assert note == "yc jobs: failed: RuntimeError"
    assert session.calls == ["rollback"]
