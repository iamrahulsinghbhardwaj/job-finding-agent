"""Signals from data we already collect (HLD §6), for confirmed Tier 1 Startups only. No news scraping.

- new_batch: yc_batch is one of the two newest batches we hold that have started (YC lists a few
  companies of future batches early: those do not count); dated by the batch's start.
- first_eng_post: the company's earliest engineering job, if it is a new posting; dated by first_seen.
  A Machine Learning Engineer post gives no signal, but counts as the first post.
- new_role: an engineering job first seen in the last NEW_ROLE_DAYS, if it is a new posting.
- team_growth: team_size is GROWTH_PERCENT or more above AND GROWTH_MIN_PEOPLE or more people above the
  size stored GROWTH_AFTER or longer ago; dated when the new size was stored.

"Engineering" is the filter's title rule only (filter.title_rejection: an engineering word, no excluded
word), not location or years: a role counts even when it is no fit for me
(the digest's Hot signals apply the whole filter). A job is a new posting only
if a run after the board's first crawl stored it (source.first_crawl_run_id): what a board lists the
first time we read it was already open, so a newly found board is never a burst of "new roles".

Writes go through db/signals.add_signal, idempotent on (company, kind, dedupe key): running detect
again, or every run, never stores an event twice. Never commits. Counts only in the report.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core.models import Tier
from jobagent.db import signals as store
from jobagent.db.models import Company, Job, Source
from jobagent.db.repo import CONFIRMED
from jobagent.ingest.yc_directory import Batch, parse_batch
from jobagent.pipeline.filter import is_unwanted_ml_role, title_rejection

LATEST_BATCHES = 2  # the newest started batch we hold and the one before it
NEW_ROLE_DAYS = 7
GROWTH_AFTER = timedelta(days=30)
GROWTH_PERCENT = 20
GROWTH_MIN_PEOPLE = 3


@dataclass
class SignalReport:
    added: Counter[str] = field(default_factory=Counter)  # new signals stored this time, by kind

    def summary(self) -> str:
        body = ", ".join(f"{kind} {n}" for kind, n in sorted(self.added.items()))
        return f"signals: {sum(self.added.values())} new" + (f" ({body})" if body else "")


def is_engineering(title: str) -> bool:
    return title_rejection(title) is None


def latest_batches(codes: set[str], today: date) -> list[Batch]:
    """The LATEST_BATCHES newest batches among these yc_batch values that have started, newest first."""
    batches = {b for b in (parse_batch(c) for c in codes) if b is not None and b.start <= today}
    return sorted(batches, reverse=True)[:LATEST_BATCHES]


def grew(before: int, now: int) -> bool:
    """At least GROWTH_PERCENT more people, and at least GROWTH_MIN_PEOPLE more (10 -> 12 is not growth)."""
    return before > 0 and now - before >= GROWTH_MIN_PEOPLE and now * 100 >= before * (100 + GROWTH_PERCENT)


def detect(session: Session, now: datetime) -> SignalReport:
    """Store every signal the rules find now; the report counts the ones that are new."""
    report = SignalReport()
    companies = session.execute(
        select(Company.id, Company.yc_batch, Company.team_size).where(
            Company.tier == Tier.T1_STARTUP.value, Company.review_status == CONFIRMED
        )
    ).all()
    _new_batch(session, companies, now, report)
    _job_signals(session, now, report)
    _team_growth(session, companies, now, report)
    return report


def _add(session: Session, report: SignalReport, kind: str, **values: Any) -> None:
    if store.add_signal(session, kind=kind, **values):
        report.added[kind] += 1


def _new_batch(session: Session, companies: Sequence[Any], now: datetime, report: SignalReport) -> None:
    latest = {b.code for b in latest_batches({c.yc_batch for c in companies if c.yc_batch}, now.date())}
    stored = store.stored_keys(session, store.NEW_BATCH)  # one read, not hundreds of repeated inserts
    for c in companies:
        batch = parse_batch(c.yc_batch or "")
        if batch is None or batch.code not in latest or (c.id, batch.code) in stored:
            continue
        start = datetime(batch.start.year, batch.start.month, batch.start.day, tzinfo=UTC)
        _add(
            session,
            report,
            store.NEW_BATCH,
            company_id=c.id,
            occurred_at=start,
            detail=batch.code,
            batch=batch.code,
        )


def _job_signals(session: Session, now: datetime, report: SignalReport) -> None:
    rows = session.execute(
        select(
            Job.company_id,
            Job.source_job_id,
            Job.title,
            Job.url,
            Job.first_seen,
            Job.id,
            Job.first_seen_run_id,
            Source.first_crawl_run_id,
        )
        .join(Source, Source.id == Job.source_id)
        .join(Company, Company.id == Job.company_id)
        .where(
            Company.tier == Tier.T1_STARTUP.value,
            Company.review_status == CONFIRMED,
            Job.merged_into_id.is_(None),  # a YC row merged into a board job is that job, not another
        )
    ).all()
    engineering = [r for r in rows if is_engineering(r.title)]
    earliest: dict[int, Any] = {}
    # a Machine Learning Engineer post gives no signal, but it was the first: a later one is not
    posts = [r for r in rows if is_engineering(r.title) or is_unwanted_ml_role(r.title)]
    for r in sorted(posts, key=lambda r: (r.first_seen, r.id)):
        earliest.setdefault(r.company_id, r)
    since = now - timedelta(days=NEW_ROLE_DAYS)
    for r in engineering:
        if not _is_new_posting(r.first_seen_run_id, r.first_crawl_run_id):
            continue
        values = {
            "company_id": r.company_id,
            "occurred_at": r.first_seen,
            "detail": r.title,
            "url": r.url,
            "job_id": r.source_job_id,
        }
        if earliest[r.company_id] is r:
            _add(session, report, store.FIRST_ENG_POST, **values)
        if r.first_seen >= since:
            _add(session, report, store.NEW_ROLE, **values)


def _is_new_posting(first_seen_run_id: int | None, first_crawl_run_id: int | None) -> bool:
    """Stored by a run after the board's first crawl (unknown either way: not new)."""
    return (
        first_seen_run_id is not None
        and first_crawl_run_id is not None
        and first_seen_run_id > first_crawl_run_id
    )


def _team_growth(session: Session, companies: Sequence[Any], now: datetime, report: SignalReport) -> None:
    before = store.sizes_at(session, now - GROWTH_AFTER)
    latest = store.sizes_at(session, now)
    for c in companies:
        if c.team_size is None or c.id not in before:
            continue
        old_size, _ = before[c.id]
        if not grew(old_size, c.team_size):
            continue
        size, seen = latest.get(c.id, (None, now))
        _add(
            session,
            report,
            store.TEAM_GROWTH,
            company_id=c.id,
            occurred_at=seen if size == c.team_size else now,
            detail=f"{old_size} -> {c.team_size}",
            new_size=c.team_size,
        )
