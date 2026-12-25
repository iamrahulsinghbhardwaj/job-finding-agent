"""Numbered digest lines: "draft 3" in a reply to run 57's digest means run 57's item 3.

Numbers are unique per run; ref_id is a job id or a company id depending on kind. resolve()
checks the target still exists. The same lines say which companies were already shown, and when
(companies_shown). Functions take a Session and never commit.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from jobagent.db import repo
from jobagent.db.models import Company, DigestItem, Job, Run

JOB = "job"
COMPANY = "company"
# outreach.created_at comes from this computer's clock, digest_attempted_at from the database's
CLOCK_SKEW = timedelta(minutes=2)


@dataclass(frozen=True)
class Resolved:
    kind: str
    target: Job | Company


def record_items(session: Session, run_id: int, items: Iterable[tuple[int, str, int]]) -> int:
    """Store (number, kind, ref_id) lines for a run; returns how many."""
    rows = [{"run_id": run_id, "number": n, "kind": kind, "ref_id": ref} for n, kind, ref in items]
    if rows:
        session.execute(insert(DigestItem), rows)
    return len(rows)


def resolve(session: Session, run_id: int, number: int) -> Resolved | None:
    """The job or company behind a number in a run's digest; None if unknown or since deleted."""
    item = session.scalars(
        select(DigestItem).where(DigestItem.run_id == run_id, DigestItem.number == number)
    ).first()
    if item is None:
        return None
    target = session.get(Job if item.kind == JOB else Company, item.ref_id)
    return Resolved(item.kind, target) if target is not None else None


def companies_shown(session: Session) -> dict[int, datetime]:
    """company id -> when a digest last showed it. Like repo.held_job_ids: runs "sent", or "sending"
    until reconcile settles them; what a "failed" run would have shown was not shown."""
    stmt = (
        select(DigestItem.ref_id, func.max(Run.digest_attempted_at).label("at"))
        .join(Run, Run.id == DigestItem.run_id)
        .where(
            DigestItem.kind == COMPANY,
            Run.digest_status.in_((repo.DIGEST_SENT, repo.DIGEST_SENDING)),
            Run.digest_attempted_at.is_not(None),
        )
        .group_by(DigestItem.ref_id)
    )
    return {r.ref_id: r.at for r in session.execute(stmt)}


def suggestion_shown(shown: Mapping[int, datetime], company_id: int, created_at: datetime) -> bool:
    """Whether a digest showed the company after this suggestion was made."""
    at = shown.get(company_id)
    return at is not None and created_at <= at + CLOCK_SKEW
