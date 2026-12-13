"""YC directory ingestion by hand (HLD §4, limits and stop rule in HLD §12).

    python -m jobagent.jobs.yc --dry-run    # fetch and count; writes nothing (DATABASE_URL optional)
    python -m jobagent.jobs.yc --apply      # fetch and upsert now (ignores the cadence), recorded
    python -m jobagent.jobs.yc --unblock    # clear a recorded block after checking the site by hand

The twice-daily run (jobs.run) ingests on its own once a day. Output is counts only: by batch,
region, skip reason and upsert outcome; never names or descriptions.
"""

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from jobagent.core.clock import now_utc
from jobagent.core.http import PoliteClient
from jobagent.core.models import YcDirectoryConfig
from jobagent.core.registry import RegistryError, load_registry, load_yc_directory
from jobagent.core.settings import Settings
from jobagent.db import ingest_runs
from jobagent.db.session import make_engine
from jobagent.ingest.yc_directory import NAME, IngestReport, IngestResult, ingest


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.yc", description="Ingest the YC directory.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="fetch and count; write nothing")
    mode.add_argument("--apply", action="store_true", help="fetch and upsert companies now")
    mode.add_argument("--unblock", action="store_true", help="clear a recorded block")
    parser.add_argument("--path", type=Path, default=Path("companies.yaml"), help="registry file")
    return parser.parse_args(argv)


def format_report(result: IngestResult) -> str:
    """Counts by batch, region, skip reason and outcome (safe for public logs)."""
    r: IngestReport = result.report
    lines = [
        f"relaxed batches: {', '.join(r.relaxed_batches) or '-'}",
        f"strict batches:  {', '.join(r.strict_batches) or '-'}",
        _counts("by batch", r.by_batch),
        _counts("by region", r.by_region),
        _counts("skipped", r.skipped),
        _counts("outcomes", r.outcomes),
        result.summary(),
    ]
    return "\n".join(lines)


def _counts(label: str, counts: dict[str, int]) -> str:
    body = ", ".join(f"{key} {n}" for key, n in sorted(counts.items())) or "-"
    return f"{label}: {body}"


async def _ingest(
    session: Session | None, config: YcDirectoryConfig, registry_slugs: frozenset[str], *, apply: bool
) -> IngestResult:
    async with PoliteClient() as http:
        return await ingest(
            session, http, config=config, registry_slugs=registry_slugs, today=now_utc().date(), apply=apply
        )


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        companies = load_registry(args.path)
        config = load_yc_directory(args.path)
    except RegistryError as exc:
        print(f"Registry error: {exc}", file=sys.stderr)
        return 1
    if config is None:
        print("No directories.yc in the registry: YC ingestion is off.", file=sys.stderr)
        return 1
    settings = Settings()
    if settings.database_url is None and not args.dry_run:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.WARNING)  # the report below is the output
    registry_slugs = frozenset(c.slug for c in companies)
    if settings.database_url is None:  # dry run without a database: no outcome preview
        print("DATABASE_URL is not set: counting only, no outcome preview.")
        result = asyncio.run(_ingest(None, config, registry_slugs, apply=False))
        print(format_report(result))
        return _exit_code(result)
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            return _with_db(session, args, config, registry_slugs)
    finally:
        engine.dispose()


def _with_db(
    session: Session, args: argparse.Namespace, config: YcDirectoryConfig, registry_slugs: frozenset[str]
) -> int:
    """--dry-run reads only the company table (it works before migration 0010); --apply and
    --unblock check the recorded block in ingest_run first."""
    if args.unblock:
        if not ingest_runs.is_blocked(session, NAME):
            print("yc: not blocked; nothing to do.")
            return 0
        ingest_runs.unblock(session, NAME)
        session.commit()
        print("yc: unblocked; the next run ingests again.")
        return 0
    if args.apply and ingest_runs.is_blocked(session, NAME):
        print("yc: blocked; check the site, then run with --unblock.", file=sys.stderr)
        return 1
    result = asyncio.run(_ingest(session, config, registry_slugs, apply=args.apply))
    print(format_report(result))
    return _exit_code(result)


def _exit_code(result: IngestResult) -> int:
    return 0 if result.status == ingest_runs.OK else 1


if __name__ == "__main__":
    sys.exit(main())
