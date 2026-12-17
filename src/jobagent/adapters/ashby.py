"""Ashby job boards: https://api.ashbyhq.com/posting-api/job-board/{tenant}?includeCompensation=true

The board endpoint returns every listed job in one response, each with its full description,
so there is no separate details endpoint: get_details() reuses the last board response.

Ordering uses `publishedAt` (the response is not sorted). Ids are UUID strings, so ties break
on the id as text. Jobs with isListed=false are hidden from the public board and skipped.
Unknown boards return 404 (checked live, Dec 2026); health_check reports an empty board as not ok.

Kept for display (never identity or filters): workplaceType (or isRemote), the pay summary when the
board shows pay, and secondaryLocations, stored apart from location_raw so the country, the Tier 1
location filter and dedupe see exactly what they saw before.
"""

from collections.abc import AsyncIterator
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from jobagent.adapters.common import (
    extract_yoe,
    html_to_text,
    joined_locations,
    pay_text,
    schema_hash,
    yearly_salary,
    years_fields,
)
from jobagent.core.contracts import QueryLedger
from jobagent.core.http import BlockedError, FetchError, PoliteClient
from jobagent.core.models import Company, HealthReport, JobDetail, RawJob, Salary, SearchSpec, SourceConfig

BASE_URL = "https://api.ashbyhq.com/posting-api/job-board"
PARAMS = {"includeCompensation": "true"}
_OLDEST = datetime.min.replace(tzinfo=UTC)
_WORKPLACE = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite"}


class AshbySource:
    full_listing = True  # one request returns the entire board

    def __init__(self, company: Company, source: SourceConfig, http: PoliteClient) -> None:
        self._company = company
        self._tenant = source.tenant
        self._http = http
        self._board: dict[str, dict[str, Any]] = {}  # job id -> listing, from the last fetch
        self.skipped = 0  # listings that failed validation in the last search (count only)
        self.unlisted = 0  # listings hidden from the public board in the last search

    @property
    def _board_url(self) -> str:
        return f"{BASE_URL}/{self._tenant}"

    async def search(
        self, spec: SearchSpec, known_job_ids: AbstractSet[str], ledger: QueryLedger | None = None
    ) -> AsyncIterator[RawJob]:
        # The whole board comes back in one request: known ids and the ledger save nothing.
        for job in await self._fetch_jobs():
            yield job

    async def get_details(self, job_id: str) -> JobDetail:
        if job_id not in self._board:
            await self._fetch_jobs()
        item = self._board.get(job_id)
        if item is None:
            raise FetchError(f"job not on board: {self._tenant}", host="api.ashbyhq.com")
        text = _description_text(item)
        return JobDetail(source_job_id=job_id, description_text=text, **years_fields(extract_yoe(text)))

    async def health_check(self) -> HealthReport:
        try:
            jobs = (await self._http.get_json(self._board_url, params=PARAMS)).get("jobs") or []
        except BlockedError as exc:
            return HealthReport(ok=False, job_count=0, schema_hash="", error=f"blocked: {exc}")
        except FetchError as exc:
            return HealthReport(ok=False, job_count=0, schema_hash="", error=str(exc))
        return HealthReport(
            ok=bool(jobs), job_count=len(jobs), schema_hash=schema_hash(jobs[0]) if jobs else ""
        )

    async def _fetch_jobs(self) -> list[RawJob]:
        data = await self._http.get_json(self._board_url, params=PARAMS)
        jobs: list[RawJob] = []
        self._board = {}
        self.skipped = 0
        self.unlisted = 0
        for item in data.get("jobs") or []:
            if item.get("isListed") is False:
                self.unlisted += 1
                continue
            try:
                job = self._to_raw_job(item)
            except (ValidationError, KeyError, TypeError):
                self.skipped += 1
                continue
            jobs.append(job)
            self._board[job.source_job_id] = item
        jobs.sort(key=lambda j: (j.posted_at or _OLDEST, j.source_job_id), reverse=True)
        return jobs

    def _to_raw_job(self, item: dict[str, Any]) -> RawJob:
        return RawJob.model_validate(
            {
                "source_job_id": str(item["id"]),
                "company_slug": self._company.slug,
                "title": item["title"],
                "location_raw": item.get("location") or "",
                "url": item["jobUrl"],
                "posted_at": item.get("publishedAt"),
                "raw": item,
                **_years(item),
                "workplace_type": _workplace(item),
                "pay_text": _pay(item),
                "salary": _salary(item),
                "secondary_locations": joined_locations(
                    s.get("location") for s in item.get("secondaryLocations") or [] if isinstance(s, dict)
                ),
            }
        )


def _workplace(item: dict[str, Any]) -> str | None:
    value = item.get("workplaceType")
    if isinstance(value, str) and value.replace("-", "").replace("_", "").lower() in _WORKPLACE:
        return _WORKPLACE[value.replace("-", "").replace("_", "").lower()]
    return "remote" if item.get("isRemote") is True else None


def _pay(item: dict[str, Any]) -> str | None:
    """The board's own pay summary, only when the company shows pay on its postings."""
    compensation = item.get("compensation") or {}
    if item.get("shouldDisplayCompensationOnJobPostings") is False or not isinstance(compensation, dict):
        return None
    return pay_text(
        compensation.get("compensationTierSummary") or compensation.get("scrapeableCompensationSalarySummary")
    )


def _salary(item: dict[str, Any]) -> Salary | None:
    """The yearly salary from the compensation tiers, when the company shows pay. Several tiers (e.g.
    by location) in one currency give their overall range; mixed currencies or none give None."""
    compensation = item.get("compensation") or {}
    if item.get("shouldDisplayCompensationOnJobPostings") is False or not isinstance(compensation, dict):
        return None
    found = [
        salary
        for tier in compensation.get("compensationTiers") or []
        if isinstance(tier, dict)
        for c in tier.get("components") or []
        if isinstance(c, dict) and c.get("compensationType") == "Salary" and c.get("interval") == "1 YEAR"
        if (salary := yearly_salary(c.get("minValue"), c.get("maxValue"), c.get("currencyCode")))
    ]
    if not found or len({s.currency for s in found}) != 1:
        return None
    return Salary(min=min(s.min for s in found), max=max(s.max for s in found), currency=found[0].currency)


def _years(item: dict[str, Any]) -> dict[str, Any]:
    text = _description_text(item)
    return {"has_description": bool(text), "description_text": text, **years_fields(extract_yoe(text))}


def _description_text(item: dict[str, Any]) -> str:
    text = (item.get("descriptionPlain") or "").replace("\xa0", " ").strip()
    return text or html_to_text(item.get("descriptionHtml") or "")
