"""Startup board crawl (HLD §5): the boards board detection found, crawled with the existing adapters.

Which boards: active Greenhouse / Lever / Ashby sources of confirmed Tier 1 Startups outside
companies.yaml (db/startup_boards). At most MAX_BOARDS_PER_RUN per run, oldest-crawled first, so with
two runs a day every board is crawled at least daily up to 2 x MAX_BOARDS_PER_RUN boards.

How (pipeline/crawl): one worker per platform host, each going through its boards one at a time,
inside one RUN_BUDGET for all of them. Every Ashby board is a request to the same API host, which
PoliteClient spaces >= 1 s apart anyway, so a worker per host costs nothing in speed and lets a
block stop that host at once. Boards not reached in time are untouched: first in line next run.

Per board:
- ok (an empty board too): jobs stored as for any source; the failure count resets.
- gone (404/410) or another company (Greenhouse names the company on every job): no jobs stored;
  3 such runs in a row (db/startup_boards.STALE_AFTER) make the board stale and send the company
  back to detection.
- blocked (403, BlockedError): the board is blocked for good and its host is stopped for the rest
  of the run (Ashby: every Ashby board). No workarounds.
- transient (timeout, 5xx, bad JSON): jobs yielded before it are kept; the count is unchanged.
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from jobagent.core.http import BlockedError, FetchError
from jobagent.core.models import Company, Platform, RawJob
from jobagent.db.startup_boards import StartupBoard
from jobagent.pipeline.names import MIN_MATCH, normalize, resembles

MAX_BOARDS_PER_RUN = 150
RUN_BUDGET = 300.0  # seconds for every startup board of a run, inside the 20-minute job
GONE_STATUSES = frozenset({404, 410})

OK = "ok"
GONE = "gone"
MISMATCH = "mismatch"
BLOCKED = "blocked"
TRANSIENT = "transient"
WAITING = "waiting"  # not reached: the run budget ran out
HOST_STOPPED = "host_stopped"  # not fetched: its host blocked another board earlier in this run
KINDS = (OK, GONE, MISMATCH, BLOCKED, TRANSIENT, WAITING, HOST_STOPPED)


def classify(exc: BaseException) -> str:
    """blocked / gone / transient for an exception raised while fetching a board."""
    if isinstance(exc, BlockedError):
        return BLOCKED
    if isinstance(exc, FetchError) and exc.status in GONE_STATUSES:
        return GONE
    return TRANSIENT


def other_company(platform: Platform, raws: Sequence[RawJob], company: Company, tenant: str) -> bool:
    """True when a Greenhouse board lists jobs of another company: no job's company_name resembles
    the company's slug, name or the board token (validated at detection). Lever and Ashby jobs carry
    no company name, so only a 404 tells there."""
    if platform is not Platform.GREENHOUSE:
        return False
    names = {r.raw.get("company_name") for r in raws}
    names = {n for n in names if isinstance(n, str) and n.strip()}
    if not names:
        return False
    keys = [
        k
        for k in dict.fromkeys(normalize(v) for v in (company.slug, company.name, tenant))
        if len(k) >= MIN_MATCH
    ]
    return not any(resembles(name, keys) for name in names)


@dataclass
class StartupReport:
    """Counts only (safe for public logs)."""

    total: int = 0  # active startup boards in the database
    selected: int = 0  # boards this run tried (the cap)
    kinds: Counter[str] = field(default_factory=Counter)
    empty: int = 0  # ok boards with no jobs
    jobs: int = 0  # jobs fetched from ok and transient boards
    went_stale: int = 0
    bad_slugs: int = 0  # companies skipped: slug rejected by the core model
    one_by_one: int = 0  # groups that failed together and were stored one board at a time

    @property
    def crawled(self) -> int:
        return sum(self.kinds[k] for k in (OK, GONE, MISMATCH, BLOCKED, TRANSIENT))

    @property
    def waiting(self) -> int:
        """Boards not crawled this run: over the cap, out of time, or behind a blocked host."""
        return self.total - self.crawled

    def summary(self) -> str:
        parts = [f"ok {self.kinds[OK]} ({self.empty} empty)"]
        parts += [f"{k} {self.kinds[k]}" for k in (GONE, MISMATCH, TRANSIENT, BLOCKED) if self.kinds[k]]
        line = (
            f"startup boards: crawled {self.crawled} of {self.total} ({', '.join(parts)}); {self.jobs} jobs"
        )
        if self.went_stale:
            line += f"; {self.went_stale} went stale"
        line += f"; {self.waiting} waiting"
        if self.one_by_one:
            line += f"; {self.one_by_one} groups stored one by one"
        return line + (f"; {self.bad_slugs} bad slugs" if self.bad_slugs else "")


def take(boards: Iterable[StartupBoard], limit: int) -> list[StartupBoard]:
    """The first `limit` boards (they come oldest-crawled first)."""
    return list(boards)[: max(limit, 0)]
