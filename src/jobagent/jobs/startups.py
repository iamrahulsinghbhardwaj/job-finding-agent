"""Startup-board crawl by hand, dry run only (HLD §5; limits in HLD §12).

    python -m jobagent.jobs.startups --dry-run [--limit N]   # fetch the boards; write nothing

The twice-daily run (jobs.run) crawls and stores them on its own (up to 150 boards a run, oldest-
crawled first). This fetches the stored boards in source-id order and prints each board's job count
(company slug, platform, count) and its outcome: ids and counts only, never board tokens or URLs.
It reads no column added by migration 0012 and writes nothing, so it works before 0012.
"""

import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from jobagent.core.http import PoliteClient
from jobagent.core.models import Tier
from jobagent.core.registry import RegistryError, load_registry, load_search_specs
from jobagent.core.settings import Settings
from jobagent.db import startup_boards as board_store
from jobagent.db.session import make_engine
from jobagent.pipeline import startup_boards as boards_
from jobagent.pipeline.crawl import StartupFetched, preview_startup_boards


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="jobagent.jobs.startups", description="Crawl startup boards (dry run)."
    )
    parser.add_argument("--dry-run", action="store_true", required=True, help="fetch, but write nothing")
    parser.add_argument("--limit", type=int, help="boards to fetch (default: all)")
    parser.add_argument("--path", type=Path, default=Path("companies.yaml"), help="registry file")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be >= 0")
    return args


def format_preview(fetched: Sequence[StartupFetched], total: int) -> str:
    """One line per board (slug, platform, job count or outcome), then the totals."""
    lines = []
    kinds: Counter[str] = Counter()
    jobs = 0
    for plan, kind, result in fetched:
        kinds[kind] += 1
        count = len(result.raws) if result is not None else 0
        if kind == boards_.OK:
            jobs += count
            detail = f"{count} jobs"
        elif result is not None and result.error:
            detail = f"{kind}: {result.error}"
        else:
            detail = kind
        lines.append(f"  {plan.company.slug}  {plan.config.platform.value}  {detail}")
    body = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())) or "-"
    lines.append(f"startup boards (dry run): fetched {len(fetched)} of {total} ({body}); {jobs} jobs")
    return "\n".join(lines)


async def _preview(session: Session, path: Path, limit: int | None) -> str:
    slugs = frozenset(c.slug for c in load_registry(path))
    spec = load_search_specs(path)[Tier.T1_STARTUP]
    found, _ = board_store.boards(session, slugs, with_state=False)
    session.rollback()  # read only: end the transaction before the network
    chosen = found if limit is None else found[:limit]
    async with PoliteClient() as http:
        fetched = await preview_startup_boards(chosen, spec, http)
    return format_preview(fetched, len(found))


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            print(asyncio.run(_preview(session, args.path, args.limit)))
    except RegistryError as exc:
        print(f"Registry error: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
