"""Empty the stored descriptions of jobs that closed over 12 months ago, to save space. Only by hand.

    python -m jobagent.jobs.trim            # count only, writes nothing
    python -m jobagent.jobs.trim --apply    # empty them; this cannot be undone

Closed = stale, and last seen on its board over 12 months ago. The job row stays, with its title and its
description hash (filled in first on older rows without one), so duplicates and "already emailed" do not
change. Jobs with an evaluation label are never touched. Prints counts only.

Brick 39 adds decisions and applications, whose jobs must be kept too. Until this module knows about them it
refuses to run once their tables exist.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, exists, func, select, text, update
from sqlalchemy.orm import Session

from jobagent.core.clock import now_utc
from jobagent.core.settings import Settings
from jobagent.db.models import Company, EvalLabel, Job
from jobagent.db.repo import STALE, description_hash
from jobagent.db.session import make_engine

CLOSED_FOR = timedelta(days=365)
UNKNOWN_TABLES = ("application", "job_decision")  # Brick 39


class TrimRefusedError(Exception):
    pass


def old_jobs(now: datetime) -> list[ColumnElement[bool]]:
    labelled = exists().where(
        EvalLabel.source_job_id == Job.source_job_id,
        EvalLabel.company_slug == Company.slug,
        Company.id == Job.company_id,
    )
    return [
        Job.status == STALE,
        Job.last_seen < now - CLOSED_FOR,
        Job.description_text.is_not(None),
        ~labelled,
    ]


def trim(session: Session, now: datetime, *, apply: bool) -> tuple[int, int]:
    """(jobs, bytes of text). Flushes, never commits."""
    for table in UNKNOWN_TABLES:
        if session.execute(text("SELECT to_regclass(:name)"), {"name": table}).scalar_one() is not None:
            raise TrimRefusedError(f'table "{table}" exists: teach jobs/trim.py to keep its jobs first')
    where = old_jobs(now)
    size = func.coalesce(func.sum(func.octet_length(Job.description_text)), 0)
    jobs, total = session.execute(select(func.count(), size).select_from(Job).where(*where)).one()
    if apply and jobs:
        missing = session.execute(
            select(Job.id, Job.description_text).where(*where, Job.description_hash.is_(None))
        ).all()
        for job_id, body in missing:
            session.execute(
                update(Job).where(Job.id == job_id).values(description_hash=description_hash(body))
            )
        session.execute(
            update(Job)
            .where(Job.id.in_(select(Job.id).where(*where)))
            .values(description_text=None)
            .execution_options(synchronize_session=False)
        )
        session.flush()
    return jobs, total


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.trim", description="Empty old job descriptions.")
    parser.add_argument("--apply", action="store_true", help="write; without it, only count")
    args = parser.parse_args(argv)
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            jobs, size = trim(session, now_utc(), apply=args.apply)
            session.commit()
    except TrimRefusedError as exc:
        print(f"trim: refused, {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    done = "emptied" if args.apply else "would be emptied (dry run, nothing written; --apply to write)"
    print(f"trim: {jobs:,} descriptions, {size / 1024:,.0f} KB, {done}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
