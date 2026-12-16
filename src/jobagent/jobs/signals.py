"""Signals stored in the last days, by kind (HLD §6; found by pipeline/signals in every run).

    python -m jobagent.jobs.signals --show [--days 14]

Counts by kind always; under CI (Actions logs are public) counts only. Locally each signal also gets a
line: date, company name and detail (a batch, a size change or a job title).
"""

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core.ci import in_ci
from jobagent.core.clock import now_utc
from jobagent.core.settings import Settings
from jobagent.db import signals as store
from jobagent.db.models import Company, Signal
from jobagent.db.session import make_engine

DEFAULT_DAYS = 14


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.signals", description="Show recent signals.")
    parser.add_argument("--show", action="store_true", required=True, help="print the recent signals")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"look back (default {DEFAULT_DAYS})")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be >= 1")
    return args


def format_signals(signals: Sequence[Signal], names: dict[int, str], days: int, *, with_names: bool) -> str:
    """Counts by kind; with_names adds one line per signal under its kind (newest first)."""
    kinds = Counter(s.kind for s in signals)
    body = ", ".join(f"{kind} {n}" for kind, n in sorted(kinds.items()))
    lines = [f"signals in the last {days} days: {len(signals)}" + (f" ({body})" if body else "")]
    if with_names:
        for kind in sorted(kinds):
            lines.append(f"{kind} ({kinds[kind]})")
            lines += [
                f"  {s.occurred_at:%Y-%m-%d}  {names.get(s.company_id, '?')}  {s.detail or ''}".rstrip()
                for s in signals
                if s.kind == kind
            ]
    return "\n".join(lines)


def show(session: Session, now: datetime, days: int, *, with_names: bool) -> str:
    """Signals that occurred in the last `days` (not later than now), formatted."""
    signals = [s for s in store.recent_signals(session, now - timedelta(days=days)) if s.occurred_at <= now]
    names: dict[int, str] = {}
    if with_names and signals:
        rows = session.execute(
            select(Company.id, Company.name).where(Company.id.in_({s.company_id for s in signals}))
        )
        names = {r.id: r.name for r in rows}
    return format_signals(signals, names, days, with_names=with_names)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            print(show(session, now_utc(), args.days, with_names=not in_ci()))
            session.rollback()  # read only
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
