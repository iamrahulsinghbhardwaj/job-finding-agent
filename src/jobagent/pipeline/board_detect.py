"""Find each startup's Greenhouse, Lever or Ashby board, deterministically (HLD §5; no LLM).

For one company (at most MAX_PAGES pages of its own site, plus the board API calls):
1. robots.txt, then the homepage, then up to two careers pages (the homepage's own careers/jobs
   links, else /careers and /jobs). A path robots.txt disallows is never fetched. A 403 or a
   challenge page stops the company: "blocked", never retried automatically.
2. Board URLs in the raw HTML, scripts included (most careers pages are rendered by JavaScript and
   carry their board links only in inline JSON, often written with escaped slashes):
   boards.greenhouse.io/<t>, job-boards.greenhouse.io/<t>, the Greenhouse embed (?for=<t>),
   jobs.lever.co/<t>, jobs.ashbyhq.com/<t>, and the boards' public API URLs.
3. A board belongs to the company when (a) its token resembles the company (slug, name or website
   domain), or (b) for Greenhouse, the board's own name resembles the company name, or (c) it is the
   only board linked from the page body (not a footer, partner, portfolio or investor section).
   Otherwise: "mismatch".
4. Matching boards are validated with the adapter's health_check(): reachable (no error) counts,
   an empty board included. When several validate: those with jobs are kept (all of them); if none
   has jobs, the first one.

Outcomes: found / not_found / mismatch / blocked / failed (db/board_checks.py has the retry rules).
Reports carry counts only: never company names, websites or board tokens.
"""

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser
from sqlalchemy.orm import Session

from jobagent.adapters import build_source
from jobagent.core.contracts import JobSource
from jobagent.core.http import BlockedError, FetchError, PoliteClient
from jobagent.core.models import BoardDetectConfig, Company, Platform, SourceConfig, Tier
from jobagent.core.robots import looks_like_challenge, robots_allows
from jobagent.db import board_checks
from jobagent.db.board_checks import BLOCKED, FAILED, FOUND, MISMATCH, NOT_FOUND, Candidate
from jobagent.ingest.yc_directory import REGIONS, parse_batch
from jobagent.pipeline.crawl import describe_error

log = logging.getLogger(__name__)

MAX_PAGES = 3  # the homepage and up to two careers pages
MAX_BOARDS = 3  # board candidates checked per company, at most
CONCURRENCY = 5  # companies checked at once (PoliteClient still limits each domain)
COMPANY_TIMEOUT = 60.0
RUN_BUDGET = 180.0  # seconds (the run has 20 minutes); companies not started by then wait
NEWEST_BATCHES = 2  # detection order: these come after the older batches (as YC newest_batches)
DEFAULT_PATHS = ("/careers", "/jobs")
GREENHOUSE_BOARD_URL = "https://boards-api.greenhouse.io/v1/boards"
PLATFORM_ORDER = (Platform.GREENHOUSE, Platform.ASHBY, Platform.LEVER)
BOARD_HOSTS = frozenset(
    {"boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com"}
)
REGION_ORDER = ("remote", "india", "europe")  # within the older batches; then the rest

_HOSTS = (
    (Platform.GREENHOUSE, r"(?:job-)?boards\.greenhouse\.io/"),
    (Platform.GREENHOUSE, r"boards-api\.greenhouse\.io/v1/boards/"),
    (Platform.LEVER, r"jobs\.lever\.co/"),
    (Platform.LEVER, r"api\.lever\.co/v0/postings/"),
    (Platform.ASHBY, r"jobs\.ashbyhq\.com/"),
    (Platform.ASHBY, r"api\.ashbyhq\.com/posting-api/job-board/"),
)
_BOARD = re.compile(
    "(?:"
    + "|".join(f"(?P<p{i}>{prefix})" for i, (_, prefix) in enumerate(_HOSTS))
    + r")(?P<rest>[^\s\"'<>\\`]*)",
    re.IGNORECASE,
)
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_NOT_TOKENS = frozenset({"embed", "jobs", "job_board", "job-board", "v1", "api", "js", "careers", "jobs.js"})
_SECTIONS = ("footer", "partner", "portfolio", "investor")
_SECTION_CSS = ", ".join(["footer"] + [f"[class*={w} i], [id*={w} i]" for w in _SECTIONS])
_CAREERS_WORDS = ("careers", "career", "jobs", "join-us", "joinus", "join", "hiring", "work-with-us")
_ESCAPES = (("\\/", "/"), ("\\u002F", "/"), ("\\u002f", "/"), ("&#x2F;", "/"), ("&#47;", "/"))
_NORMAL = re.compile(r"[^a-z0-9]")
_MIN_MATCH = 3


class SiteBlockedError(Exception):
    """The company's site refused us (403) or showed a challenge page: stop, record, no workaround."""


# --- board references in a page ----------------------------------------------------------------


@dataclass(frozen=True, order=True)
class BoardRef:
    platform: Platform
    tenant: str


@dataclass
class PageBoards:
    """Boards a site links: in the page body, or only in footer/partner/portfolio/investor sections;
    plus boards the site's own pages redirected to (strong evidence: they match by themselves)."""

    body: dict[BoardRef, int] = field(default_factory=dict[BoardRef, int])  # ref -> mentions
    footer: set[BoardRef] = field(default_factory=set[BoardRef])
    redirected: set[BoardRef] = field(default_factory=set[BoardRef])

    def merge(self, other: "PageBoards") -> None:
        for ref, n in other.body.items():
            self.body[ref] = self.body.get(ref, 0) + n
        self.footer |= other.footer
        self.footer -= set(self.body)
        self.redirected |= other.redirected

    @property
    def all(self) -> list[BoardRef]:
        """Redirect targets first, then body refs (most mentioned first), then footer-only refs."""
        redirected = sorted(self.redirected, key=lambda r: (PLATFORM_ORDER.index(r.platform), r.tenant))
        body = sorted(
            set(self.body) - self.redirected,
            key=lambda r: (-self.body[r], PLATFORM_ORDER.index(r.platform), r.tenant),
        )
        footer = sorted(
            self.footer - set(self.body) - self.redirected,
            key=lambda r: (PLATFORM_ORDER.index(r.platform), r.tenant),
        )
        return redirected + body + footer


def board_refs(text: str) -> Counter[BoardRef]:
    """Every board reference in raw HTML/JS text, counted; escaped slashes are undone first."""
    for escaped, plain in _ESCAPES:
        text = text.replace(escaped, plain)
    refs: Counter[BoardRef] = Counter()
    canonical: dict[tuple[Platform, str], BoardRef] = {}
    for match in _BOARD.finditer(text):
        index = next(i for i in range(len(_HOSTS)) if match.group(f"p{i}"))
        platform = _HOSTS[index][0]
        token = _token(platform, match.group("rest"))
        if token is None:
            continue
        ref = canonical.setdefault((platform, token.lower()), BoardRef(platform, token))
        refs[ref] += 1
    return refs


def _token(platform: Platform, rest: str) -> str | None:
    parts = urlsplit(f"https://x/{rest}")
    first = unquote(parts.path.strip("/").split("/", 1)[0])
    if platform is Platform.GREENHOUSE and first.lower() == "embed":
        values = parse_qs(parts.query).get("for") or []
        first = values[0] if values else ""
    if not _TOKEN.fullmatch(first) or first.lower() in _NOT_TOKENS:
        return None
    return first.lower() if platform is not Platform.ASHBY else first


def page_boards(html: str) -> PageBoards:
    """Boards in one page, split into body and footer-only (rule c counts body boards only)."""
    everywhere = board_refs(html)
    if not everywhere:
        return PageBoards()
    in_sections: Counter[BoardRef] = Counter()
    try:
        tree = LexborHTMLParser(html)
        for node in tree.css(_SECTION_CSS):
            in_sections += board_refs(node.html or "")
    except (ValueError, RuntimeError):  # unparsable HTML: every reference counts as body
        in_sections = Counter()
    canonical = {(r.platform, r.tenant.lower()): r for r in everywhere}
    sections = Counter({canonical.get((r.platform, r.tenant.lower()), r): n for r, n in in_sections.items()})
    body = {ref: n - sections[ref] for ref, n in everywhere.items() if n - sections[ref] > 0}
    footer = {ref for ref in everywhere if ref not in body}
    return PageBoards(body=body, footer=footer)


def careers_paths(html: str, root: str) -> list[str]:
    """Up to two same-site careers/jobs pages linked from the homepage (paths, no query)."""
    host = _bare_host(urlsplit(root).hostname or "")
    paths: list[str] = []
    try:
        anchors = LexborHTMLParser(html).css("a[href]")
    except (ValueError, RuntimeError):
        return []
    for anchor in anchors:
        url = urlsplit(urljoin(root + "/", anchor.attributes.get("href") or ""))
        if url.scheme not in ("http", "https") or _bare_host(url.hostname or "") != host:
            continue
        path = url.path.rstrip("/") or "/"
        words = f"{path.lower()} {(anchor.text() or '').lower()}"
        if path != "/" and any(w in words for w in _CAREERS_WORDS) and path not in paths:
            paths.append(path)
        if len(paths) == MAX_PAGES - 1:
            break
    return paths


# --- does a board belong to the company? -------------------------------------------------------


def normalize(text: str) -> str:
    return _NORMAL.sub("", text.lower())


def company_keys(candidate: Candidate) -> list[str]:
    """Normalized forms of the company: slug, name, and the website's domain label."""
    host = _bare_host(urlsplit(candidate.website).hostname or "")
    label = host.split(".")[0] if host else ""
    keys = [normalize(candidate.slug), normalize(candidate.name), normalize(label)]
    return [k for k in dict.fromkeys(keys) if len(k) >= _MIN_MATCH]


def resembles(text: str | None, keys: Iterable[str]) -> bool:
    """Equal, or one contains the other, after normalizing (at least 3 characters each)."""
    value = normalize(text or "")
    if len(value) < _MIN_MATCH:
        return False
    return any(value == key or value in key or key in value for key in keys)


# --- one company -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Detection:
    outcome: str
    reason: str  # a short code for the report, e.g. "no_board", "token", "board_name", "only_board"
    boards: tuple[tuple[BoardRef, int], ...] = ()  # kept boards and their job counts
    error: str | None = None  # type and host only


BuildSource = Callable[[Company, SourceConfig, PoliteClient], JobSource]


async def detect(http: PoliteClient, candidate: Candidate, *, build: BuildSource = build_source) -> Detection:
    """Look for, match and validate one company's board. Never raises for a site problem."""
    root = site_root(candidate.website)
    if root is None:
        return Detection(NOT_FOUND, "no_website")
    try:
        boards = await _site_boards(http, root, company_keys(candidate))
    except SiteBlockedError as exc:
        return Detection(BLOCKED, str(exc))
    except FetchError as exc:
        return Detection(FAILED, "fetch", error=describe_error(exc))
    if not boards.all:
        return Detection(NOT_FOUND, "no_board")
    matched = await _matching(http, candidate, boards)
    if not matched:
        return Detection(MISMATCH, "mismatch")
    return await _validated(http, candidate, matched, build)


async def _site_boards(http: PoliteClient, root: str, keys: Sequence[str]) -> PageBoards:
    robots = await _robots(http, root)
    found = PageBoards()
    home = await _page(http, root, "/", robots)
    if isinstance(home, BoardRef):
        found.redirected.add(home)
        return found  # the site itself redirects to its board
    if home is not None:
        found.merge(page_boards(home))
    if any(resembles(ref.tenant, keys) for ref in found.body):
        return found  # the homepage already links the company's own board
    paths = (careers_paths(home, root) if home else []) or list(DEFAULT_PATHS)
    for path in paths[: MAX_PAGES - 1]:
        page = await _page(http, root, path, robots)
        if isinstance(page, BoardRef):
            found.redirected.add(page)
            return found  # e.g. /careers -> jobs.ashbyhq.com/<t>
        if page is not None:
            found.merge(page_boards(page))
    return found


async def _robots(http: PoliteClient, root: str) -> str:
    try:
        return await http.get_text(f"{root}/robots.txt")
    except BlockedError:
        raise SiteBlockedError("site_403") from None
    except FetchError as exc:
        if exc.status is not None and 400 <= exc.status < 500:
            return ""  # no robots.txt: everything allowed
        raise


async def _page(http: PoliteClient, root: str, path: str, robots: str) -> str | BoardRef | None:
    """The page's HTML when it ends on the company's own site; the board when a redirect ended on a
    board host; None when robots.txt disallows it, it does not exist, or it ended anywhere else (the
    content of another site is discarded, never parsed)."""
    if not robots_allows(robots, path):
        return None
    try:
        page = await http.get_page(f"{root}{path}")
    except BlockedError:
        raise SiteBlockedError("site_403") from None
    except FetchError as exc:
        if exc.status is not None and 400 <= exc.status < 500:
            return None  # no such page
        raise
    final_host = (urlsplit(page.url).hostname or "").lower()
    if final_host in BOARD_HOSTS:
        refs = board_refs(page.url)
        return next(iter(refs), None)
    if not _same_site(final_host, urlsplit(root).hostname or ""):
        return None
    if looks_like_challenge(page.text[:20000]):
        raise SiteBlockedError("challenge")
    return page.text


def _same_site(host: str, root_host: str) -> bool:
    """The company's own site: the same host (www. or not), or a subdomain of it."""
    host, root = _bare_host(host), _bare_host(root_host)
    return bool(root) and (host == root or host.endswith(f".{root}"))


async def _matching(
    http: PoliteClient, candidate: Candidate, boards: PageBoards
) -> list[tuple[BoardRef, str]]:
    keys = company_keys(candidate)
    matched: list[tuple[BoardRef, str]] = []
    for ref in boards.all[:MAX_BOARDS]:
        if ref in boards.redirected:
            matched.append((ref, "redirect"))
        elif resembles(ref.tenant, keys):
            matched.append((ref, "token"))
        elif ref.platform is Platform.GREENHOUSE and resembles(
            await _greenhouse_name(http, ref.tenant), keys
        ):
            matched.append((ref, "board_name"))
        elif ref in boards.body and len(boards.body) == 1:
            matched.append((ref, "only_board"))
    return matched


async def _greenhouse_name(http: PoliteClient, token: str) -> str | None:
    try:
        data = await http.get_json(f"{GREENHOUSE_BOARD_URL}/{token}")
    except FetchError:
        return None
    name = data.get("name") if isinstance(data, dict) else None
    return name if isinstance(name, str) else None


async def _validated(
    http: PoliteClient, candidate: Candidate, matched: Sequence[tuple[BoardRef, str]], build: BuildSource
) -> Detection:
    company = Company(
        slug=candidate.slug,
        name=candidate.name,
        tier=Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
    )
    valid: list[tuple[BoardRef, int, str]] = []
    for ref, reason in matched:
        report = await build(
            company, SourceConfig(platform=ref.platform, tenant=ref.tenant), http
        ).health_check()
        if report.error is None:
            valid.append((ref, report.job_count, reason))
        elif report.error.startswith("blocked"):
            return Detection(BLOCKED, "board_403", error=f"BlockedError: {ref.platform.value}")
    if not valid:
        return Detection(NOT_FOUND, "invalid_board")
    with_jobs = [v for v in valid if v[1] > 0]
    kept = with_jobs or valid[:1]
    return Detection(FOUND, kept[0][2], boards=tuple((ref, jobs) for ref, jobs, _ in kept))


def board_url(ref: BoardRef) -> str:
    """The public board page, to open in a browser."""
    hosts = {
        Platform.GREENHOUSE: "https://job-boards.greenhouse.io",
        Platform.LEVER: "https://jobs.lever.co",
        Platform.ASHBY: "https://jobs.ashbyhq.com",
    }
    return f"{hosts[ref.platform]}/{ref.tenant}"


def site_root(website: str) -> str | None:
    url = urlsplit(website.strip())
    if url.scheme not in ("http", "https") or not url.hostname:
        return None
    return f"{url.scheme}://{url.hostname}" + (f":{url.port}" if url.port else "")


def _bare_host(host: str) -> str:
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


# --- which companies, in what order ------------------------------------------------------------


def batch_start(candidate: Candidate, today: date) -> date | None:
    """The start of the company's YC batch when it is still upcoming; None once started (or unknown)."""
    batch = parse_batch(candidate.yc_batch or "")
    return batch.start if batch is not None and batch.start > today else None


def order_candidates(candidates: Iterable[Candidate], today: date) -> list[Candidate]:
    """Older batches first: the YC ingestion keeps only hiring companies of 10-500 people from them,
    the likeliest to run a job board (13 Dec 2026: 0 boards in 50 newest-batch companies). Within
    them: remote, India, Europe, then the rest. Then the NEWEST_BATCHES latest started batches.
    Within a group, companies hiring now (company.is_hiring, refreshed daily) first, then newest
    batch first; no batch (not from YC) counts as older, after dated ones.
    Upcoming batches are not checked (run_detection holds them back as not_started); if given,
    they go last."""
    items = list(candidates)
    batches = {c.yc_batch: parse_batch(c.yc_batch or "") for c in items}
    started = sorted({b for b in batches.values() if b is not None and b.start <= today})
    newest = set(started[-NEWEST_BATCHES:])

    def key(c: Candidate) -> tuple[int, int, int, int]:
        batch = batches[c.yc_batch]
        regions = set(c.regions)
        group = len(REGION_ORDER)  # older batches, the rest
        if batch is not None and batch.start > today:
            group = len(REGION_ORDER) + 2
        elif batch in newest:
            group = len(REGION_ORDER) + 1
        else:
            for i, name in enumerate(REGION_ORDER):
                if regions & REGIONS[name]:
                    group = i
                    break
        start = -(batch.year * 12 + batch.month) if batch else 0
        return (group, 0 if c.is_hiring else 1, start, c.company_id)

    return sorted(items, key=key)


# --- one detection run -------------------------------------------------------------------------


@dataclass
class DetectReport:
    """Counts only (safe for public logs)."""

    checked: int = 0
    waiting: int = 0  # candidates left for later runs
    not_started: int = 0  # upcoming YC batches: no requests, looked at once the batch starts
    outcomes: Counter[str] = field(default_factory=Counter[str])
    reasons: Counter[str] = field(default_factory=Counter[str])
    boards: Counter[str] = field(default_factory=Counter[str])  # platform -> boards kept
    # (company name, board): for local output only (jobs.boards prints it outside CI), never logged
    found: list[tuple[str, BoardRef]] = field(default_factory=list[tuple[str, BoardRef]])

    def summary(self, *, applied: bool) -> str:
        outcomes = ", ".join(f"{n} {k}" for k, n in sorted(self.outcomes.items())) or "none"
        boards = ", ".join(f"{k} {n}" for k, n in sorted(self.boards.items())) or "none"
        verb = "saved" if applied else "would save"
        head = f"boards: checked {self.checked} ({outcomes}); {verb} {boards}"
        return f"{head}; {self.waiting} waiting; {self.not_started} not started"


async def run_detection(
    session: Session,
    http: PoliteClient,
    *,
    config: BoardDetectConfig,
    registry_slugs: AbstractSet[str],
    now: datetime,
    apply: bool,
    limit: int | None = None,
    build: BuildSource = build_source,
    budget_seconds: float = RUN_BUDGET,
) -> DetectReport:
    """Check up to the day's remaining cap (or `limit`). With apply: record outcomes and save found
    boards as sources, then commit. Without (dry run): write nothing, and read neither board_check
    nor company.regions / is_hiring (no retry state, no region or hiring order): it works before
    migration 0011."""
    if apply:
        room = (
            limit if limit is not None else max(0, config.per_day - board_checks.checked_today(session, now))
        )
    else:  # a dry run reads no board_check, company.regions or is_hiring: works before 0011
        room = limit if limit is not None else config.per_day
    today = now.date()
    found = board_checks.candidates(session, now, registry_slugs, with_state=apply)
    upcoming = [(c, start) for c in found if (start := batch_start(c, today)) is not None]
    ordered = order_candidates([c for c in found if batch_start(c, today) is None], today)
    chosen = ordered[: max(0, room)]
    report = DetectReport(waiting=len(ordered) - len(chosen), not_started=len(upcoming))
    if apply:
        for candidate, start in upcoming:  # no requests: looked at once the batch starts
            board_checks.record(
                session,
                candidate.company_id,
                board_checks.NOT_STARTED,
                now=now,
                retry_days=config.retry_days,
                retry_at=datetime.combine(start, time(), tzinfo=UTC),
            )
        session.commit()  # no transaction stays open during the network phase
    results = await _detect_all(http, chosen, build, budget_seconds)
    for candidate, detection in zip(chosen, results, strict=True):
        if detection is None:  # out of time: not checked, waits for the next run
            report.waiting += 1
            continue
        report.checked += 1
        report.outcomes[detection.outcome] += 1
        report.reasons[detection.reason] += 1
        for ref, _ in detection.boards:
            report.boards[ref.platform.value] += 1
            report.found.append((candidate.name, ref))
        if apply:
            _save(session, candidate, detection, now=now, retry_days=config.retry_days)
    if apply:
        session.commit()
    log.info("%s", report.summary(applied=apply))  # counts only
    return report


async def _detect_all(
    http: PoliteClient, chosen: Sequence[Candidate], build: BuildSource, budget_seconds: float
) -> list[Detection | None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(candidate: Candidate) -> Detection | None:
        async with gate:
            if loop.time() >= deadline:
                return None
            try:
                return await asyncio.wait_for(detect(http, candidate, build=build), COMPANY_TIMEOUT)
            except TimeoutError:
                return Detection(FAILED, "timeout", error="TimeoutError")
            except Exception as exc:  # one company's problem never stops the others
                return Detection(FAILED, "error", error=describe_error(exc))

    return list(await asyncio.gather(*(one(c) for c in chosen)))


def _save(
    session: Session, candidate: Candidate, detection: Detection, *, now: datetime, retry_days: int
) -> None:
    first = detection.boards[0][0] if detection.boards else None
    board_checks.record(
        session,
        candidate.company_id,
        detection.outcome,
        now=now,
        retry_days=retry_days,
        platform=first.platform if first else None,
        tenant=first.tenant if first else None,
        error=detection.error,
    )
    for ref, _ in detection.boards:
        board_checks.save_source(session, candidate.company_id, ref.platform, ref.tenant)
