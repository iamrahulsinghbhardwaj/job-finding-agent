"""Job-board detection by hand (HLD §5; limits in HLD §12).

    python -m jobagent.jobs.boards --dry-run [--limit 10]   # check the next startups; write nothing
    python -m jobagent.jobs.boards --apply [--limit N]      # check and save (default: the day's cap left)

The twice-daily run (jobs.run) does this on its own, up to board_detect.per_day companies a day.
Output is counts by outcome, reason and platform. Locally (not under CI) it also lists the found
boards (company name and board URL) so they can be opened; under CI, counts only.
"""

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from jobagent.core.ci import in_ci
from jobagent.core.clock import now_utc
from jobagent.core.http import PoliteClient
from jobagent.core.models import BoardDetectConfig
from jobagent.core.registry import RegistryError, load_board_detect, load_registry
from jobagent.core.settings import Settings
from jobagent.db.session import make_engine
from jobagent.pipeline.board_detect import DetectReport, board_url, run_detection

DRY_RUN_LIMIT = 10


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.boards", description="Find startups' job boards.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="check, but write nothing")
    mode.add_argument("--apply", action="store_true", help="check and save outcomes and boards")
    parser.add_argument("--limit", type=int, help=f"companies to check (dry run default {DRY_RUN_LIMIT})")
    parser.add_argument("--path", type=Path, default=Path("companies.yaml"), help="registry file")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be >= 0")
    return args


def format_report(report: DetectReport, *, applied: bool) -> str:
    """Counts by outcome, reason and platform (safe for public logs)."""
    lines = [
        _counts("outcomes", report.outcomes),
        _counts("reasons", report.reasons),
        _counts("boards", report.boards),
        report.summary(applied=applied),
    ]
    return "\n".join(lines)


def format_found(report: DetectReport) -> str:
    """Found boards (company name and board URL), to open by hand. Local only: refuses under CI."""
    if in_ci():
        raise RuntimeError("found boards are printed locally only, never in CI logs")
    lines = [f"  {name}: {board_url(ref)}" for name, ref in report.found]
    return "found boards:\n" + ("\n".join(lines) if lines else "  -")


def _counts(label: str, counts: dict[str, int]) -> str:
    body = ", ".join(f"{key} {n}" for key, n in sorted(counts.items())) or "-"
    return f"{label}: {body}"


async def _detect(
    session: Session, config: BoardDetectConfig, slugs: frozenset[str], *, apply: bool, limit: int | None
) -> DetectReport:
    async with PoliteClient() as http:
        return await run_detection(
            session, http, config=config, registry_slugs=slugs, now=now_utc(), apply=apply, limit=limit
        )


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        companies = load_registry(args.path)
        config = load_board_detect(args.path)
    except RegistryError as exc:
        print(f"Registry error: {exc}", file=sys.stderr)
        return 1
    if config is None:
        print("No board_detect in the registry: board detection is off.", file=sys.stderr)
        return 1
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.WARNING)  # the report below is the output
    limit = DRY_RUN_LIMIT if args.dry_run and args.limit is None else args.limit
    slugs = frozenset(c.slug for c in companies)
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            report = asyncio.run(_detect(session, config, slugs, apply=args.apply, limit=limit))
    finally:
        engine.dispose()
    print(format_report(report, applied=args.apply))
    if not in_ci():  # names and board URLs: local output only, never in public Actions logs
        print("\n" + format_found(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
