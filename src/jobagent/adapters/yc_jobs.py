"""YC company job pages: https://www.ycombinator.com/companies/{slug}/jobs (public; robots.txt allows it).

The page is server-rendered with its data embedded as JSON (Inertia: the `data-page` attribute of the
root element, component WaasShowJobsPage). `props.jobPostings` holds every open role of the company,
with YC's own structured fields; the list has no description. One job's page (WaasShowJobPage,
`props.job.description`, markdown) has it: get_details fetches it, but only while the run's
DetailBudget allows (a count and the YC step's deadline). Checked live on 16-17 Dec 2026 (Revion).

Kept per job:
- id: YC's numeric id. URL: the YC job page, never `applyUrl` (Work at a Startup, behind a login).
- salaryRange ("£90K - £150K GBP") -> a structured yearly Salary; unparseable text goes to pay_text.
- minExperience: "3+ years" -> min_yoe 3; "Any (new grads ok)" -> unknown (None), never 0.
- visa -> visa_text (pipeline/visa.from_yc reads it).
- createdAt is relative ("28 days"): posted_at = now - that, to the day. The store keeps the first
  value (upsert_jobs keep_posted_at), so a later "29 days" never moves it.

A 403, a challenge page or a redirect off www.ycombinator.com (a login wall) raises BlockedError:
the caller stops the whole host for the run. No workarounds.
"""

import html
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from jobagent.adapters.common import extract_yoe, pay_text, schema_hash, years_fields
from jobagent.core.clock import now_utc
from jobagent.core.contracts import QueryLedger
from jobagent.core.http import BlockedError, FetchError, PoliteClient
from jobagent.core.models import (
    Company,
    HealthReport,
    JobDetail,
    RawJob,
    Salary,
    SearchSpec,
    SourceConfig,
)
from jobagent.core.robots import looks_like_challenge

HOST = "www.ycombinator.com"
SITE = f"https://{HOST}"
ROBOTS_URL = f"{SITE}/robots.txt"
LIST_COMPONENT = "WaasShowJobsPage"
JOB_COMPONENT = "WaasShowJobPage"

_DATA_PAGE = re.compile(r'data-page="([^"]*)"')
_SYMBOLS = {"$": "USD", "£": "GBP", "€": "EUR", "₹": "INR"}
_AMOUNT = re.compile(r"([$£€₹])?\s*(\d+(?:[.,]\d+)*)\s*([KkMm])?")
_OTHER_UNIT = re.compile(r"\d[A-JLN-Za-jln-z]")  # "20L" (lakh), "20LPA": a unit we do not read
_MIN_YEARLY = 1_000  # a smaller yearly figure is a unit we did not read
_CODE = re.compile(r"\b([A-Z]{3})\b")
_MIN_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.IGNORECASE)
_AGO = re.compile(
    r"(?:about|over|almost|less than)?\s*(\d+|an?|one)\s+(minute|hour|day|week|month|year)s?", re.IGNORECASE
)
_UNIT_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_MARK = re.compile(r"(?m)^\s{0,3}(?:#{1,6}\s+|>\s?)|[*_`]{1,3}")


class YcPageError(FetchError):
    """The page is not the YC page we know (no embedded data, another component): a layout change."""


@dataclass
class DetailBudget:
    """Job-page fetches left in this run, and until when (the YC step's deadline, a monotonic time).
    Shared by every YC source of the run; get_details refuses once either is used up."""

    remaining: int
    deadline: float = float("inf")
    clock: Callable[[], float] = time.monotonic
    used: int = field(default=0, init=False)

    def take(self) -> bool:
        if self.remaining <= 0 or self.clock() >= self.deadline:
            return False
        self.remaining -= 1
        self.used += 1
        return True


def jobs_url(slug: str) -> str:
    return f"{SITE}/companies/{slug}/jobs"


def jobs_path(slug: str) -> str:
    return f"/companies/{slug}/jobs"


class YcJobsSource:
    full_listing = True  # the page lists every open role of the company

    def __init__(
        self,
        company: Company,
        source: SourceConfig,
        http: PoliteClient,
        *,
        details: DetailBudget | None = None,
        now: Callable[[], datetime] = now_utc,
    ) -> None:
        self._company = company
        self._slug = source.tenant
        self._http = http
        self._details = details
        self._now = now
        self._listing: dict[str, dict[str, Any]] = {}  # job id -> listing item, from the last search
        self._fetched: dict[str, JobDetail] = {}
        self.skipped = 0  # listings that failed validation (count only)

    async def search(
        self, spec: SearchSpec, known_job_ids: AbstractSet[str], ledger: QueryLedger | None = None
    ) -> AsyncIterator[RawJob]:
        # One page holds every role: known ids and the ledger save nothing.
        props = await self._props(jobs_url(self._slug), LIST_COMPONENT)
        now = self._now()
        self._listing = {}
        self.skipped = 0
        for item in props.get("jobPostings") or []:
            try:
                job = self._to_raw_job(item, now)
            except (ValidationError, KeyError, TypeError, ValueError):
                self.skipped += 1
                continue
            self._listing[job.source_job_id] = item
            yield job

    async def get_details(self, job_id: str) -> JobDetail:
        """The job page's description and years. Refused (FetchError) when the listing was not read
        this run or the run's DetailBudget is used up: the job is then ranked on its title."""
        if job_id in self._fetched:
            return self._fetched[job_id]
        item = self._listing.get(job_id)
        if item is None:
            raise FetchError("job not in this run's listing", host=HOST)
        if self._details is None or not self._details.take():
            raise FetchError("job page budget used up", host=HOST)
        props = await self._props(_job_url(item), JOB_COMPONENT)
        job = props.get("job")
        description = job.get("description") if isinstance(job, dict) else None
        text = markdown_to_text(description if isinstance(description, str) else "")
        stated = min_experience(item.get("minExperience"))
        years: dict[str, int | None] = (
            {"min_yoe": stated, "max_yoe": None} if stated is not None else years_fields(extract_yoe(text))
        )
        detail = JobDetail(source_job_id=job_id, description_text=text, **years)
        self._fetched[job_id] = detail
        return detail

    async def health_check(self) -> HealthReport:
        try:
            props = await self._props(jobs_url(self._slug), LIST_COMPONENT)
        except BlockedError as exc:
            return HealthReport(ok=False, job_count=0, schema_hash="", error=f"blocked: {exc}")
        except FetchError as exc:
            return HealthReport(ok=False, job_count=0, schema_hash="", error=str(exc))
        jobs = props.get("jobPostings") or []
        return HealthReport(ok=True, job_count=len(jobs), schema_hash=schema_hash(jobs[0]) if jobs else "")

    async def _props(self, url: str, component: str) -> dict[str, Any]:
        page = await self._http.get_page(url)
        final = urlsplit(page.url)
        if final.hostname != HOST or final.path.startswith(("/authenticate", "/login", "/signin")):
            raise BlockedError(f"login wall at {final.hostname}", host=HOST)
        if looks_like_challenge(page.text):
            raise BlockedError(f"challenge page from {HOST}", host=HOST)
        return page_props(page.text, component)

    def _to_raw_job(self, item: dict[str, Any], now: datetime) -> RawJob:
        salary_text = item.get("salaryRange") if isinstance(item.get("salaryRange"), str) else None
        salary = parse_salary(salary_text)
        visa = item.get("visa") if isinstance(item.get("visa"), str) else None
        return RawJob.model_validate(
            {
                "source_job_id": str(int(item["id"])),
                "company_slug": self._company.slug,
                "title": item["title"],
                "location_raw": item.get("location") or "",
                "url": _job_url(item),
                "posted_at": created_at(item.get("createdAt"), now),
                "raw": item,
                "min_yoe": min_experience(item.get("minExperience")),
                "pay_text": None if salary else pay_text(salary_text),
                "salary": salary,
                "visa_text": (visa or "").strip()[:200] or None,
            }
        )


def page_props(page_html: str, component: str) -> dict[str, Any]:
    """`props` of the page's embedded Inertia JSON; YcPageError when it is missing or another page."""
    match = _DATA_PAGE.search(page_html)
    if match is None:
        raise YcPageError("no embedded page data", host=HOST)
    try:
        data = json.loads(html.unescape(match.group(1)))
    except ValueError:
        raise YcPageError("embedded page data is not JSON", host=HOST) from None
    props = data.get("props") if isinstance(data, dict) else None
    if not isinstance(props, dict) or data.get("component") != component:
        raise YcPageError("unexpected page component", host=HOST)
    return props


def parse_salary(text: str | None) -> Salary | None:
    """ "£90K - £150K GBP" -> Salary(90000, 150000, "GBP"); one figure is min = max. None (the text is
    kept as pay_text) when the currency is unknown, there are no amounts, or a unit we do not read
    ("₹20L", lakh) or a figure under 1,000 shows we would misread it."""
    if not text or _OTHER_UNIT.search(text):
        return None
    amounts = [(sym, _number(num, unit)) for sym, num, unit in _AMOUNT.findall(text) if num]
    if not amounts or len(amounts) > 2:
        return None
    code = _CODE.search(text)
    symbols = {sym for sym, _ in amounts if sym}
    currency = code.group(1) if code else (_SYMBOLS[next(iter(symbols))] if len(symbols) == 1 else None)
    if currency is None:
        return None
    values = [value for _, value in amounts]
    if min(values) < _MIN_YEARLY:
        return None
    try:
        return Salary(min=values[0], max=values[-1], currency=currency)
    except ValidationError:
        return None


def _number(num: str, unit: str) -> int:
    value = float(num.replace(",", ""))
    scale = {"k": 1_000, "m": 1_000_000}.get(unit.lower(), 1)
    return round(value * scale)


def min_experience(value: Any) -> int | None:
    """YC's minExperience: "3+ years" -> 3. "Any (new grads ok)" and anything else -> None (unknown),
    so the experience rule never rejects a role that takes any level."""
    if not isinstance(value, str):
        return None
    match = _MIN_YEARS.search(value)
    return int(match.group(1)) if match else None


def created_at(value: Any, now: datetime) -> datetime | None:
    """ "28 days" / "about 1 month" / "3 hours" -> now minus that, at the start of the day (UTC)."""
    if not isinstance(value, str):
        return None
    match = _AGO.search(value)
    if match is None:
        return None
    count = match.group(1).lower()
    n = 1 if count in ("a", "an", "one") else int(count)
    day = (now - timedelta(days=n * _UNIT_DAYS[match.group(2).lower()])).date()
    return datetime(day.year, day.month, day.day, tzinfo=now.tzinfo)


def markdown_to_text(text: str) -> str:
    """Plain text from YC's markdown description: links keep their text, heading/quote/emphasis marks go."""
    plain = _MD_MARK.sub("", _MD_LINK.sub(r"\1", text.replace("\r\n", "\n")))
    return "\n".join(line.rstrip() for line in plain.split("\n")).strip()


def _job_url(item: dict[str, Any]) -> str:
    path = item.get("url")
    if not isinstance(path, str) or not path.startswith("/companies/"):
        raise ValueError("job url is not a YC company job page")
    return SITE + path
