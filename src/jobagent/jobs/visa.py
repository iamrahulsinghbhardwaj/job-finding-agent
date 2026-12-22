"""Re-label stored jobs' visa labels from their stored fields, once, after a visa rule change.

    python -m jobagent.jobs.visa --relabel --dry-run   # how many labels would change, from -> to
    python -m jobagent.jobs.visa --relabel             # store the new labels

A listing without a description keeps its stored label on later crawls, so a rule change in
pipeline/visa (e.g. "US citizen/visa only" is Unknown for a job only outside the US) does not reach
rows stored before it. This recomputes the label of every active job with a listing visa field (YC)
and stores the ones that differ. Counts only: never titles or text.

A row whose description text is not stored (only jobs that pass the filter keep it) may hold a label
read from that description (e.g. a company board's posting, merged with its YC listing). Its label is
not recomputed from the YC field alone; it changes only where the YC field may set it (a missing or
Unknown label, as in dedupe) or to undo the old citizens-only rule on a job only outside the US.
"""

import argparse
import sys
from collections import Counter
from collections.abc import Sequence

from sqlalchemy.orm import Session

from jobagent.core.settings import Settings
from jobagent.db import repo
from jobagent.db.session import make_engine
from jobagent.pipeline.visa import NO_SPONSORSHIP, UNKNOWN, citizens_only, stored_label


def new_label(row: repo.VisaFields) -> str | None:
    """The row's recomputed label, or its stored one where its own evidence is not stored."""
    label = stored_label(
        country=row.country,
        location_raw=row.location_raw,
        description=row.description,
        yc_visa=row.visa_text,
    )
    if row.description:  # every input is stored: recompute
        return label
    if row.visa_label in (None, UNKNOWN):  # the YC field may fill a missing label (as in dedupe)
        return label
    if row.visa_label == NO_SPONSORSHIP and label == UNKNOWN and citizens_only(row.visa_text):
        return label  # the old citizens-only rule on a job only outside the US
    return row.visa_label


def relabels(rows: Sequence[repo.VisaFields]) -> dict[int, str]:
    """Job id -> its new label, for the rows whose label changes."""
    out: dict[int, str] = {}
    for row in rows:
        label = new_label(row)
        if label is not None and label != row.visa_label:
            out[row.job_id] = label
    return out


def format_changes(rows: Sequence[repo.VisaFields], changes: dict[int, str], *, dry_run: bool) -> str:
    before = {row.job_id: row.visa_label for row in rows}
    moves = Counter((before[job_id], label) for job_id, label in changes.items())
    detail = ", ".join(f"{old} -> {new} {n}" for (old, new), n in sorted(moves.items(), key=str)) or "none"
    verb = "would change" if dry_run else "changed"
    mode = " (dry run)" if dry_run else ""
    return f"visa relabel{mode}: {len(rows)} jobs checked, {len(changes)} {verb} ({detail})"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.visa", description="Re-label stored visa labels.")
    parser.add_argument("--relabel", action="store_true", required=True, help="recompute stored labels")
    parser.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    args = parser.parse_args(argv)
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set: put it in .env (see .env.example).", file=sys.stderr)
        return 2
    engine = make_engine(settings.require("database_url"))
    try:
        with Session(engine) as session:
            rows = repo.jobs_with_visa_text(session)
            changes = relabels(rows)
            if not args.dry_run:
                repo.save_visa_labels(session, changes)
                session.commit()
            print(format_changes(rows, changes, dry_run=args.dry_run))
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
