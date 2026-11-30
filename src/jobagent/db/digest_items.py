"""Numbered digest lines: "draft 3" in a reply to run 57's digest means run 57's item 3.

Numbers are unique per run; ref_id is a job id or a company id depending on kind. resolve()
checks the target still exists. Functions take a Session and never commit.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from jobagent.db.models import Company, DigestItem, Job

JOB = "job"
COMPANY = "company"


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
