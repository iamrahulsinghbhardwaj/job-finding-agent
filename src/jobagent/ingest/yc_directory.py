"""YC company directory -> Tier 1 Startups (HLD §4; limits and stop rule in HLD §12).

The public directory (ycombinator.com/companies) is backed by an Algolia index. Its app id and a
time-limited search key are in the /companies page (window.AlgoliaOpts); they rotate, so they are
read from the page at the start of every ingestion and never stored or hardcoded.

robots.txt (checked every ingestion) allows /companies and disallows only /companies?* (filtered
page URLs). We never request those: the filtered data comes from the index, queried directly at
low volume, within these limits:
- at most once a day (companies.yaml directories.yc.cadence_hours);
- one query per batch in the window, one page each when it fits, and at most MAX_REQUESTS
  requests per ingestion (robots.txt, the page, the batch list and the batch queries);
- PoliteClient: the project User-Agent, a delay between requests, no cookies;
- stop rule: a 403, a challenge page, or robots.txt disallowing /companies -> DirectoryBlockedError.
  The caller records the ingestion as "blocked", which disables it until cleared on purpose.

Which companies (HLD §4, companies.yaml directories.yc):
- the `newest_batches` most recent batches that have started, plus any upcoming batch: active,
  and by default any team size, hiring optional (tracked with or without openings);
- older batches that started within `batch_years`: active, hiring, team size within `team_size`.

Logs and reports carry counts only (by batch, region, outcome): never names, keys or descriptions.
"""

import base64
import binascii
import json
import logging
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from sqlalchemy.orm import Session

from jobagent.core.http import BlockedError, PoliteClient
from jobagent.core.models import YcDirectoryConfig
from jobagent.db import ingest_runs, repo
from jobagent.pipeline.crawl import describe_error

log = logging.getLogger(__name__)

SITE = "https://www.ycombinator.com"
ROBOTS_URL = f"{SITE}/robots.txt"
PAGE_PATH = "/companies"
PAGE_URL = f"{SITE}{PAGE_PATH}"
INDEX = "YCCompany_production"
ROBOT_NAME = "jobagent"  # the product token of PoliteClient's User-Agent
MAX_REQUESTS = 25
HITS_PER_PAGE = 1000  # Algolia's maximum; the largest batch has about 400 companies
ATTRIBUTES = (
    "name",
    "slug",
    "website",
    "one_liner",
    "batch",
    "team_size",
    "status",
    "isHiring",
    "all_locations",
    "regions",
    "industry",
    "subindustry",
    "tags",
)

# Season -> (start month, short code). Short codes as YC writes them: W24, X25 (Spring), S24, F24.
SEASONS = {"winter": (1, "W"), "spring": (4, "X"), "summer": (7, "S"), "fall": (10, "F")}
_SHORT = {"w": "winter", "x": "spring", "sp": "spring", "s": "summer", "f": "fall"}
_LONG_BATCH = re.compile(r"(winter|spring|summer|fall)\s+(\d{4})")
_SHORT_BATCH = re.compile(r"(w|x|sp|s|f)(\d{2})")
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_OPTS = re.compile(r"window\.AlgoliaOpts\s*=\s*(\{.*?\})\s*;", re.DOTALL)
_CHALLENGE = ("challenge-platform", "cf-challenge", "captcha", "just a moment...")

REGIONS = {  # report buckets: a company counts in each bucket it belongs to
    "india": {"India"},
    "europe": {"Europe", "United Kingdom"},
    "us_canada": {"America / Canada", "United States of America", "Canada"},
    "remote": {"Remote", "Fully Remote", "Partly Remote"},
}


class DirectoryBlockedError(Exception):
    """The stop rule fired (403, challenge page, robots.txt). Message is safe to log."""


class DirectoryChangedError(Exception):
    """The page or index no longer looks as expected (e.g. no AlgoliaOpts). Safe to log."""


class RequestBudgetError(Exception):
    """An ingestion would exceed MAX_REQUESTS."""


# --- batches -----------------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class Batch:
    year: int
    month: int  # the batch's start month: 1 Winter, 4 Spring, 7 Summer, 10 Fall
    name: str = field(compare=False)  # as the directory writes it, e.g. "Fall 2026"

    @property
    def start(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def code(self) -> str:
        """Short code, e.g. "F26" (fits company.yc_batch)."""
        season = next(s for s, (month, _) in SEASONS.items() if month == self.month)
        return f"{SEASONS[season][1]}{self.year % 100:02d}"


def parse_batch(name: str) -> Batch | None:
    """ "Winter 2024", "Spring 2025", "Summer 2026", "Fall 2026", or short codes "W24", "X25"/"Sp25",
    "S26", "F26". None for anything else (e.g. "Unspecified")."""
    text = " ".join(name.split()).lower()
    if match := _LONG_BATCH.fullmatch(text):
        season, year = match.group(1), int(match.group(2))
    elif match := _SHORT_BATCH.fullmatch(text):
        season, year = _SHORT[match.group(1)], 2000 + int(match.group(2))
    else:
        return None
    return Batch(year, SEASONS[season][0], name.strip())


@dataclass(frozen=True)
class BatchPlan:
    relaxed: list[Batch]  # newest started batches + upcoming batches: newest_rules
    strict: list[Batch]  # older batches in the window: active + hiring + team size


def select_batches(names: Iterable[str], today: date, config: YcDirectoryConfig) -> BatchPlan:
    """Split the directory's batch names into relaxed and strict sets (see the module docstring)."""
    batches = sorted({b for b in (parse_batch(n) for n in names) if b is not None})
    started = [b for b in batches if b.start <= today]
    upcoming = [b for b in batches if b.start > today]
    newest = started[-config.newest_batches :] if config.newest_batches else []
    window_start = date(today.year - config.batch_years, today.month, 1)
    strict = [b for b in started if b.start >= window_start and b not in newest]
    return BatchPlan(relaxed=newest + upcoming, strict=strict)


# --- robots.txt and the page -------------------------------------------------------------------


def robots_allows(robots_txt: str, path: str, robot: str = ROBOT_NAME) -> bool:
    """Whether robots.txt lets `robot` fetch `path` (Google's rules: the most specific matching
    group, else "*"; the longest matching pattern wins, Allow on a tie; `*` and `$` supported)."""
    groups = _robot_groups(robots_txt)
    named = [rules for agents, rules in groups if any(a != "*" and a in robot.lower() for a in agents)]
    chosen = named or [rules for agents, rules in groups if "*" in agents]
    rules = [rule for group in chosen for rule in group]
    best: tuple[int, bool] | None = None  # (pattern length, allow)
    for allow, pattern in rules:
        if pattern and _robots_match(pattern, path):
            candidate = (len(pattern), allow)
            if best is None or candidate > best:
                best = candidate
    return True if best is None else best[1]


def _robot_groups(text: str) -> list[tuple[set[str], list[tuple[bool, str]]]]:
    groups: list[tuple[set[str], list[tuple[bool, str]]]] = []
    agents: set[str] = set()
    rules: list[tuple[bool, str]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if rules:  # a new group starts
                groups.append((agents, rules))
                agents, rules = set(), []
            agents.add(value.lower())
        elif key in ("allow", "disallow") and agents:
            rules.append((key == "allow", value))
    if agents:
        groups.append((agents, rules))
    return groups


def _robots_match(pattern: str, path: str) -> bool:
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in pattern.rstrip("$"))
    return re.match(regex + ("$" if pattern.endswith("$") else ""), path) is not None


@dataclass(frozen=True)
class AlgoliaConfig:
    app_id: str
    api_key: str = field(repr=False)  # never printed or logged
    index: str


def looks_like_challenge(html: str) -> bool:
    lower = html.lower()
    return any(marker in lower for marker in _CHALLENGE)


def read_algolia_config(html: str) -> AlgoliaConfig:
    """The app id and current search key from window.AlgoliaOpts in the /companies page."""
    match = _OPTS.search(html)
    try:
        opts = json.loads(match.group(1)) if match else None
    except json.JSONDecodeError:
        opts = None
    if not isinstance(opts, dict):
        raise DirectoryChangedError("no window.AlgoliaOpts in the /companies page")
    app_id, key = opts.get("app"), opts.get("key")
    if not (isinstance(app_id, str) and app_id.isalnum() and isinstance(key, str) and key):
        raise DirectoryChangedError("window.AlgoliaOpts has no app id or key")
    allowed = _key_indices(key)
    if allowed is not None and INDEX not in allowed:
        raise DirectoryChangedError(f"the search key no longer allows the index {INDEX}")
    return AlgoliaConfig(app_id=app_id, api_key=key, index=INDEX)


def _key_indices(key: str) -> set[str] | None:
    """Indices a secured Algolia key is restricted to (None: unknown or unrestricted)."""
    try:
        decoded = base64.b64decode(key + "=" * (-len(key) % 4)).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    restrict = parse_qs(decoded[64:]).get("restrictIndices")  # 64-char HMAC, then the parameters
    return {i.strip() for value in restrict for i in value.split(",")} if restrict else None


# --- the index ---------------------------------------------------------------------------------


@dataclass
class Budget:
    """Counts requests; refuses the one that would pass MAX_REQUESTS."""

    cap: int = MAX_REQUESTS
    used: int = 0

    def spend(self) -> None:
        if self.used >= self.cap:
            raise RequestBudgetError(f"more than {self.cap} requests needed")
        self.used += 1


async def _search(
    http: PoliteClient, config: AlgoliaConfig, budget: Budget, params: Mapping[str, str | int]
) -> dict[str, Any]:
    budget.spend()
    host = f"https://{config.app_id.lower()}-dsn.algolia.net"
    auth = {"x-algolia-application-id": config.app_id, "x-algolia-api-key": config.api_key}
    try:
        return await http.get_json(f"{host}/1/indexes/{config.index}", params={**params, **auth})
    except BlockedError:
        raise DirectoryBlockedError("HTTP 403 from the directory index") from None


async def batch_names(http: PoliteClient, config: AlgoliaConfig, budget: Budget) -> list[str]:
    """Every batch name in the directory, from the batch facet (one request, no hits)."""
    params = {"query": "", "hitsPerPage": 0, "facets": "batch", "maxValuesPerFacet": 1000}
    data = await _search(http, config, budget, params)
    return sorted((data.get("facets") or {}).get("batch") or {})


async def batch_hits(
    http: PoliteClient, config: AlgoliaConfig, budget: Budget, batch: Batch, *, hiring: bool
) -> list[dict[str, Any]]:
    """Active companies of one batch (hiring only when `hiring`); more pages only if needed."""
    facet_filters = [[f"batch:{batch.name}"], ["status:Active"]] + ([["isHiring:true"]] if hiring else [])
    hits: list[dict[str, Any]] = []
    page = 0
    while True:
        params = {
            "query": "",
            "hitsPerPage": HITS_PER_PAGE,
            "page": page,
            "facetFilters": json.dumps(facet_filters),
            "attributesToRetrieve": ",".join(ATTRIBUTES),
            "attributesToHighlight": "",
        }
        data = await _search(http, config, budget, params)
        hits += data.get("hits") or []
        page += 1
        if page >= int(data.get("nbPages") or 0):
            return hits


# --- companies ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class YcCompany:
    slug: str
    name: str
    website: str | None
    one_liner: str | None
    yc_batch: str  # short code, e.g. "F26"
    team_size: int | None
    hq_location: str | None
    niche: str | None
    regions: frozenset[str]


def keep_reason(hit: Mapping[str, Any], *, strict: bool, config: YcDirectoryConfig) -> str | None:
    """None when the company qualifies; else why not (the query filters too: this double-checks)."""
    if hit.get("status") != "Active":
        return "not_active"
    rules = config.newest_rules
    if (strict or rules.hiring_required) and hit.get("isHiring") is not True:
        return "not_hiring"
    if strict or not rules.any_size:
        size = hit.get("team_size")
        low, high = config.team_size
        if not isinstance(size, int) or isinstance(size, bool) or not low <= size <= high:
            return "team_size"
    return None


def to_company(hit: Mapping[str, Any]) -> YcCompany | None:
    """Map one index hit to a company; None when it lacks a usable slug, name or batch."""
    slug = _text(hit.get("slug"), 100)
    name = _text(hit.get("name"), 200)
    batch = parse_batch(str(hit.get("batch") or ""))
    if not slug or not _SLUG.fullmatch(slug) or not name or batch is None:
        return None
    size = hit.get("team_size")
    regions = hit.get("regions")
    return YcCompany(
        slug=slug,
        name=name,
        website=_website(hit.get("website")),
        one_liner=_text(hit.get("one_liner"), 300),
        yc_batch=batch.code,
        team_size=size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
        hq_location=_text(str(hit.get("all_locations") or "").split(";")[0], 200),
        niche=niche(hit),
        regions=frozenset(r for r in regions if isinstance(r, str))
        if isinstance(regions, list)
        else frozenset(),
    )


def niche(hit: Mapping[str, Any]) -> str | None:
    """A short label from the industry tags: the most specific subindustry ("B2B -> Infrastructure"
    -> "Infrastructure"), else the first tag that is not the industry itself, else the industry."""
    industry = _text(hit.get("industry"), 100)
    sub = str(hit.get("subindustry") or "")
    if "->" in sub:
        return _text(sub.rsplit("->", 1)[1], 100)
    tags = hit.get("tags")
    for tag in tags if isinstance(tags, list) else []:
        if isinstance(tag, str) and tag.strip() and tag.strip() != industry:
            return _text(tag, 100)
    return industry if industry and industry != "Unspecified" else None


def region_buckets(regions: AbstractSet[str]) -> list[str]:
    buckets = [name for name, members in REGIONS.items() if regions & members]
    return buckets or ["other"]


def _text(value: object, limit: int) -> str | None:
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text[:limit] or None


def _website(value: object) -> str | None:
    text = _text(value, 500)
    if not text or urlsplit(text).scheme not in ("http", "https") or not urlsplit(text).hostname:
        return None
    return text


# --- one ingestion -----------------------------------------------------------------------------


@dataclass
class IngestReport:
    """Counts only (safe for public logs)."""

    relaxed_batches: list[str] = field(default_factory=list[str])
    strict_batches: list[str] = field(default_factory=list[str])
    by_batch: Counter[str] = field(default_factory=Counter)  # batch code -> companies kept
    by_region: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)  # reason -> hits not kept
    outcomes: Counter[str] = field(default_factory=Counter)  # repo.YC_* -> companies
    requests: int = 0

    @property
    def kept(self) -> int:
        return sum(self.by_batch.values())

    def as_counts(self) -> dict[str, Any]:
        return {
            "relaxed_batches": self.relaxed_batches,
            "strict_batches": self.strict_batches,
            "by_batch": dict(sorted(self.by_batch.items())),
            "by_region": dict(sorted(self.by_region.items())),
            "skipped": dict(sorted(self.skipped.items())),
            "outcomes": dict(sorted(self.outcomes.items())),
            "requests": self.requests,
        }


async def fetch_companies(
    http: PoliteClient, config: YcDirectoryConfig, today: date, report: IngestReport
) -> list[YcCompany]:
    """robots.txt, the page, the batch list, then one query per selected batch. Raises
    DirectoryBlockedError (stop rule), DirectoryChangedError, RequestBudgetError or FetchError."""
    budget = Budget()
    try:
        budget.spend()
        if not robots_allows(await http.get_text(ROBOTS_URL), PAGE_PATH):
            raise DirectoryBlockedError("robots.txt now disallows /companies")
        budget.spend()
        html = await http.get_text(PAGE_URL)
    except BlockedError:
        raise DirectoryBlockedError("HTTP 403 from ycombinator.com") from None
    finally:
        report.requests = budget.used
    if looks_like_challenge(html):
        raise DirectoryBlockedError("the /companies page is a challenge page")
    algolia = read_algolia_config(html)
    try:
        plan = select_batches(await batch_names(http, algolia, budget), today, config)
        report.relaxed_batches = [b.code for b in plan.relaxed]
        report.strict_batches = [b.code for b in plan.strict]
        companies: dict[str, YcCompany] = {}
        for strict, batches in ((False, plan.relaxed), (True, plan.strict)):
            hiring = strict or config.newest_rules.hiring_required
            for batch in batches:
                for hit in await batch_hits(http, algolia, budget, batch, hiring=hiring):
                    _collect(hit, strict, config, report, companies)
    finally:
        report.requests = budget.used
    return list(companies.values())


def _collect(
    hit: Mapping[str, Any],
    strict: bool,
    config: YcDirectoryConfig,
    report: IngestReport,
    companies: dict[str, YcCompany],
) -> None:
    reason = keep_reason(hit, strict=strict, config=config)
    company = to_company(hit) if reason is None else None
    if reason is None and company is None:
        reason = "unusable"
    if reason is not None or company is None:
        report.skipped[reason or "unusable"] += 1
        return
    if company.slug in companies:
        report.skipped["duplicate"] += 1
        return
    companies[company.slug] = company
    report.by_batch[company.yc_batch] += 1
    for bucket in region_buckets(company.regions):
        report.by_region[bucket] += 1


def apply_companies(
    session: Session, companies: Sequence[YcCompany], registry_slugs: AbstractSet[str], report: IngestReport
) -> None:
    """Upsert every company (repo.upsert_yc_company: tier rules); count outcomes. Never commits."""
    for c in companies:
        outcome = repo.upsert_yc_company(
            session,
            registry_slugs=registry_slugs,
            slug=c.slug,
            name=c.name,
            website=c.website,
            one_liner=c.one_liner,
            yc_batch=c.yc_batch,
            team_size=c.team_size,
            hq_location=c.hq_location,
            niche=c.niche,
        )
        report.outcomes[outcome] += 1


def preview_companies(
    session: Session, companies: Sequence[YcCompany], registry_slugs: AbstractSet[str], report: IngestReport
) -> None:
    """What apply_companies would do, without writing (for --dry-run)."""
    current = repo.companies_by_slug(session, [c.slug for c in companies])
    for c in companies:
        report.outcomes[repo.yc_outcome(current.get(c.slug), c.slug, registry_slugs)] += 1


# --- recorded runs: cadence and stop rule ------------------------------------------------------

NAME = "yc"


@dataclass(frozen=True)
class IngestResult:
    status: str  # ingest_runs.OK / FAILED / BLOCKED
    report: IngestReport
    error: str | None = None  # type, host and status only

    def summary(self) -> str:
        r = self.report
        outcomes = ", ".join(f"{n} {k}" for k, n in sorted(r.outcomes.items())) or "no changes"
        head = f"yc: {self.status}, {r.kept} companies from {len(r.by_batch)} batches ({outcomes})"
        return f"{head}, {r.requests} requests" + (f"; {self.error}" if self.error else "")


async def ingest(
    session: Session | None,
    http: PoliteClient,
    *,
    config: YcDirectoryConfig,
    registry_slugs: AbstractSet[str],
    today: date,
    apply: bool,
) -> IngestResult:
    """One ingestion. With apply: recorded in ingest_run and committed (a block disables future
    ingestions). Without: fetches and previews (when a session is given), writes nothing. Never
    raises on a fetch problem."""
    if apply and session is None:
        raise ValueError("apply needs a database session")
    run_id = None
    if apply and session is not None:
        run_id = ingest_runs.start(session, NAME)
        session.commit()
    report = IngestReport()
    status, error = ingest_runs.OK, None
    try:
        companies = await fetch_companies(http, config, today, report)
        if session is not None and apply:
            apply_companies(session, companies, registry_slugs, report)
        elif session is not None:
            preview_companies(session, companies, registry_slugs, report)
    except DirectoryBlockedError as exc:
        status, error = ingest_runs.BLOCKED, str(exc)
    except Exception as exc:  # a directory problem must never stop the caller (the daily run)
        status, error = ingest_runs.FAILED, describe_error(exc)
    if status != ingest_runs.OK and session is not None:
        session.rollback()
        report.outcomes.clear()  # nothing was written
    if run_id is not None and session is not None:
        ingest_runs.finish(session, run_id, status, report.as_counts(), error)
        session.commit()
    result = IngestResult(status, report, error)
    log.info("%s", result.summary())  # counts only
    return result


async def ingest_if_due(
    session: Session,
    http: PoliteClient,
    *,
    config: YcDirectoryConfig | None,
    registry_slugs: AbstractSet[str],
    now: datetime,
) -> str:
    """For the twice-daily run: ingest (and write) only when due and not blocked. Returns a note."""
    if config is None:
        return "yc: off (no directories.yc in companies.yaml)"
    if ingest_runs.is_blocked(session, NAME):
        return "yc: blocked; check the site, then run python -m jobagent.jobs.yc --unblock"
    if not ingest_runs.is_due(ingest_runs.last_success(session, NAME), now, config.cadence_hours):
        return "yc: not due"
    result = await ingest(
        session, http, config=config, registry_slugs=registry_slugs, today=now.date(), apply=True
    )
    return result.summary()
