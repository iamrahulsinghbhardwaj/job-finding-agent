"""Which companies.yaml job boards have stopped working, and the digest's warning about them.

After every full sending run each registry source is judged: BAD when the crawl reported an error (gone,
blocked, timed out, not stored) or when a whole-board platform listed nothing although we have stored jobs
from it. Two bad runs in a row are worth a warning; one is usually a hiccup.

Kept in source.crawl_state["health"]: {"bad": runs in a row, "since": ISO time of the first, "why",
"warned_run": the run whose digest said so}. A good run removes it. An outage is said in one email only: it
counts as said once that run's digest was sent (or may have been); a failed send says it again.
Startup boards have their own rules (db/startup_boards) and are not judged here.

Functions take a Session and never commit.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from jobagent.core.models import Platform
from jobagent.db.models import Company, Job, Run, Source
from jobagent.db.repo import DIGEST_FAILED

KEY = "health"
WARN_AFTER = 2  # bad runs in a row
WHOLE_BOARD = frozenset({Platform.GREENHOUSE.value, Platform.LEVER.value, Platform.ASHBY.value})
NAMES_SHOWN = 10
ERROR = "error"
EMPTY = "empty"
_PLAIN = {ERROR: "could not be read", EMPTY: "lists no jobs"}
_IST = ZoneInfo("Asia/Kolkata")

SourceKey = tuple[str, str]  # (company slug, "platform:tenant")


@dataclass(frozen=True)
class Crawled:
    """What this run saw of one source."""

    fetched: int
    errors: int


@dataclass(frozen=True)
class BoardWarning:
    text: str
    source_ids: tuple[int, ...]  # to mark as said when the digest goes out


def record(session: Session, crawled: Mapping[SourceKey, Crawled], now: datetime) -> int:
    """Update every source's health from this run; returns how many are bad. A source that was not crawled
    (now blocked, or removed from companies.yaml) loses its state: there is nothing to warn about."""
    slugs = {slug for slug, _ in crawled}
    rows = session.execute(
        select(Source, Company.slug)
        .join(Company, Company.id == Source.company_id)
        .where(or_(Company.slug.in_(slugs), Source.crawl_state.has_key(KEY)))
    ).all()
    seen = {source.id: crawled.get((slug, f"{source.platform}:{source.tenant}")) for source, slug in rows}
    empty = [
        source.id
        for source, _ in rows
        if (found := seen[source.id]) and not found.fetched and source.platform in WHOLE_BOARD
    ]
    had_jobs = set(session.scalars(select(Job.source_id).where(Job.source_id.in_(empty)).distinct()))
    bad = 0
    for source, _ in rows:
        found = seen[source.id]
        why = None
        if found is not None and found.errors:
            why = ERROR
        elif source.id in had_jobs:
            why = EMPTY
        bad += why is not None
        _save(source, why, now)
    session.flush()
    return bad


def _save(source: Source, why: str | None, now: datetime) -> None:
    others = {k: v for k, v in source.crawl_state.items() if k != KEY}
    before: dict[str, Any] = source.crawl_state.get(KEY) or {}
    if why is not None:
        since = before.get("since") or now.isoformat()
        others[KEY] = {**before, "bad": before.get("bad", 0) + 1, "since": since, "why": why}
    if others != source.crawl_state:
        source.crawl_state = others


def warning(session: Session) -> BoardWarning | None:
    """One line for every board that is bad WARN_AFTER runs in a row and not said yet."""
    rows = session.execute(
        select(Source.id, Company.name, Source.crawl_state)
        .join(Company, Company.id == Source.company_id)
        .where(Source.crawl_state.has_key(KEY))
        .order_by(Company.name, Source.id)
    ).all()
    bad = [(r.id, r.name, r.crawl_state[KEY]) for r in rows if r.crawl_state[KEY]["bad"] >= WARN_AFTER]
    said = _said(session, [health.get("warned_run") for _, _, health in bad])
    due = [(i, name, health) for i, name, health in bad if health.get("warned_run") not in said]
    if not due:
        return None
    shown = [
        f"{name} ({_PLAIN[health['why']]}, since {_day(health['since'])})"
        for _, name, health in due[:NAMES_SHOWN]
    ]
    more = f" and {len(due) - NAMES_SHOWN} more" if len(due) > NAMES_SHOWN else ""
    one = len(due) == 1
    text = (
        f"{'This job board' if one else 'These job boards'} may have stopped working, so new jobs there "
        f"may be missing: {', '.join(shown)}{more}. Check {'it' if one else 'them'} in companies.yaml."
    )
    return BoardWarning(text, tuple(i for i, _, _ in due))


def mark_said(session: Session, source_ids: Sequence[int], run_id: int) -> None:
    """Record, before sending, that this run's digest carries the warning."""
    if not source_ids:
        return
    for source in session.scalars(select(Source).where(Source.id.in_(source_ids))):
        health = source.crawl_state.get(KEY)
        if health:
            source.crawl_state = {**source.crawl_state, KEY: {**health, "warned_run": run_id}}
    session.flush()


def _said(session: Session, run_ids: Iterable[int | None]) -> set[int]:
    """Of these runs, those whose digest was sent or may have been."""
    ids = {i for i in run_ids if i is not None}
    if not ids:
        return set()
    stmt = select(Run.id).where(Run.id.in_(ids), Run.digest_status.is_not(None))
    return set(session.scalars(stmt.where(Run.digest_status != DIGEST_FAILED)))


def _day(iso: str) -> str:
    return f"{datetime.fromisoformat(iso).astimezone(_IST):%-d %b}"
