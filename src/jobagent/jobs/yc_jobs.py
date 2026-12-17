"""YC job pages by hand, dry run only (HLD §5, Brick 27).

    python -m jobagent.jobs.yc_jobs --dry-run [--limit N]   # fetch YC job pages; write nothing

The twice-daily run (jobs.run) fetches and stores them on its own (up to 120 pages a run). This takes
the hiring startups in the run's order (not fetched lately first, companies without a board first),
reads robots.txt, fetches each company's YC jobs page (no job pages) and prints the job count per
company: slugs only locally; under CI, counts only. It writes nothing and reads no column added by
migration 0014, so it works before it.
"""

import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from jobagent.core.ci import in_ci
from jobagent.core.clock import now_utc
from jobagent.core.http import PoliteClient
from jobagent.core.models import SearchSpec
from jobagent.core.registry import RegistryError, load_registry
from jobagent.core.settings import Settings
from jobagent.db import yc_jobs as store
from jobagent.db.session import make_engine
from jobagent.pipeline import yc_jobs as yc_jobs_

DRY_SPEC = SearchSpec(keywords=[], countries=[])  # the YC page lists every role; the spec is unused


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.yc_jobs", description="YC job pages (dry run).")
    parser.add_argument("--dry-run", action="store_true", required=True, help="fetch, but write nothing")
    parser.add_argument("--limit", type=int, default=10, help="companies to fetch (default 10)")
    parser.add_argument("--path", type=Path, default=Path("companies.yaml"), help="registry file")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit must be >= 0")
    return args


def format_preview(fetch: yc_jobs_.YcFetch, total: int, *, with_names: bool) -> str:
    """One line per company (slug, board or not, job count or outcome) locally, then the totals."""
    lines = []
    kinds: Counter[str] = Counter()
    jobs = 0
    for result in fetch.results:
        kinds[result.kind] += 1
        if result.kind == yc_jobs_.OK:
            jobs += len(result.raws)
            detail = f"{len(result.raws)} jobs"
        else:
            detail = f"{result.kind}: {result.error}" if result.error else result.kind
        if with_names:
            board = "board" if result.target.has_board else "no board"
            lines.append(f"  {result.target.company.slug}  ({board})  {detail}")
    body = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())) or "-"
    line = f"yc jobs (dry run): fetched {len(fetch.results)} of {total} ({body}); {jobs} jobs"
    if fetch.host != yc_jobs_.HOST_OK:
        line += f"; host {fetch.host}: {fetch.error}"
    lines.append(line)
    return "\n".join(lines)


async def _preview(session: Session, path: Path, limit: int) -> str:
    slugs = frozenset(c.slug for c in load_registry(path))
    found, _ = store.targets(session, slugs)
    session.rollback()  # read only: end the transaction before the network
    chosen = yc_jobs_.order(found, now_utc())[:limit]
    async with PoliteClient() as http:
        fetch = await yc_jobs_.fetch(chosen, DRY_SPEC, http)  # known=None: no job pages
    return format_preview(fetch, len(found), with_names=not in_ci())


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
