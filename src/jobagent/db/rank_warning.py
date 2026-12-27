"""The digest's one warning when AI ranking failed for some jobs, at most once a day.

A job the AI could not rank keeps its rule score only as a marker (ranking.model = "rule"): it is not
emailed, and every run tries it again (pipeline/rank). This warning says why and how many are waiting.
It makes an email even when there is nothing else to send.

Said is an ingest_run row named "rank_warning" with the day and the run: it counts once that run's digest
was sent (or may have been); a failed send says it again.

Functions take a Session and never commit. The text holds counts and fixed words only.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core import llm
from jobagent.db import ingest_runs, repo
from jobagent.db.models import IngestRun, Run

NAME = "rank_warning"
BUDGET = "budget"
FAILED = "AI ranking failed"
UNFINISHED = "AI ranking is not finished"
PLAIN = {
    llm.NO_CREDIT: "OpenAI credit is empty or its spending limit is reached",
    llm.BAD_KEY: "OpenAI refused the API key",
    llm.RATE_LIMIT: "OpenAI's rate limit was reached",
    llm.UNREACHABLE: "OpenAI could not be reached",
    llm.UNUSABLE: "OpenAI gave no usable answer",
}


@dataclass(frozen=True)
class RankFailures:
    """What went wrong in this run's ranking."""

    jobs: Mapping[int, str] = field(default_factory=dict)  # job id -> why (an llm reason, or BUDGET)
    step: str | None = None  # nothing could be ranked at all: why, in plain words (`jobs`: those held back)


def warning(session: Session, failures: RankFailures, today: date) -> str | None:
    """The line for today's email, or None: nothing failed, or a digest already said it today."""
    text = _text(session, failures)
    return None if text is None or _said(session, today) else text


def mark_said(session: Session, run_id: int, today: date) -> None:
    """Record, before sending, that this run's digest carries the warning."""
    row_id = ingest_runs.start(session, NAME)
    ingest_runs.finish(session, row_id, ingest_runs.OK, {"day": today.isoformat(), "run": run_id})


def _text(session: Session, failures: RankFailures) -> str | None:
    emailed = repo.held_job_ids(session)  # sent before rule scores were held back: nothing waits
    reasons = Counter(why for job_id, why in failures.jobs.items() if job_id not in emailed)
    n = reasons.total()
    waiting = "1 job is waiting" if n == 1 else f"{n or 'no'} jobs are waiting"
    if failures.step:
        return f"{FAILED}: {failures.step}, {waiting}. The next run tries again."
    if not n:
        return None
    failed = [why for why, _ in reasons.most_common() if why != BUDGET]
    if not failed:
        return f"{UNFINISHED}: this run used all its tokens, {waiting}. The next run tries again."
    main = next((why for why in (llm.NO_CREDIT, llm.BAD_KEY) if why in reasons), failed[0])
    return f"{FAILED}: {PLAIN.get(main, PLAIN[llm.UNUSABLE])}, {waiting}. The next run tries again."


def _said(session: Session, today: date) -> bool:
    rows = session.scalars(
        select(IngestRun.counts).where(
            IngestRun.name == NAME, IngestRun.counts["day"].astext == today.isoformat()
        )
    )
    runs = [counts["run"] for counts in rows]
    stmt = select(Run.id).where(
        Run.id.in_(runs), Run.digest_status.is_not(None), Run.digest_status != repo.DIGEST_FAILED
    )
    return bool(runs) and session.scalars(stmt.limit(1)).first() is not None
