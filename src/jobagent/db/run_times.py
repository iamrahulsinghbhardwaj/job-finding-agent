"""How long each full sending run took (ingest_run rows named "run_time"), and the digest's warning about
slow and unfinished runs.

A row is "running" from process start and "ok" at the end, with counts = seconds, slowest step, its
seconds, and whether the run's own digest already warned about it. A row still "running" long after its
start is a run that was killed or crashed. Each run is reported in one email only (see `warning`).

Functions take a Session and never commit. Counts hold step names and seconds only.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.core.timing import StepTimer
from jobagent.db import ingest_runs
from jobagent.db.models import IngestRun, Run
from jobagent.db.repo import DIGEST_SENT

NAME = "run_time"
LIMIT_MINUTES = 20  # .github/workflows/run.yml timeout-minutes
LIMIT = timedelta(minutes=LIMIT_MINUTES)
SLOW_SECONDS = 16 * 60
LOG_URL = "https://github.com/iamrahulsinghbhardwaj/job-finding-agent/actions/workflows/run.yml"
IST = ZoneInfo("Asia/Kolkata")

# Step names as the timer records them -> plain words for the email
PLAIN = {
    "reply commands": "reading your reply commands",
    "yc directory": "reading the YC directory",
    "board detection": "looking for new company boards",
    "crawl prepare": "preparing the crawl",
    "crawl fetch": "reading company job boards",
    "crawl store": "saving jobs from company boards",
    "yc pages wait": "reading YC job pages",
    "yc pages store": "saving YC jobs",
    "signals and filter": "filtering jobs",
    "profile": "reading the CV",
    "ranking": "ranking jobs",
    "suggestions": "choosing startups to suggest",
    "digest": "building the email",
}


@dataclass
class RunClock:
    """This run's timer, its history row (None: dry run, --company run, or it could not be written) and
    whether its own digest warned about it."""

    timer: StepTimer
    row_id: int | None = None
    failed: bool = False  # the row should exist but could not be written: said in the run summary
    warned: bool = False


def start(session: Session) -> int:
    return ingest_runs.start(session, NAME)


def finish(session: Session, clock: RunClock) -> None:
    if clock.row_id is None:
        return
    name, seconds = clock.timer.slowest or ("", 0.0)
    counts = {
        "seconds": round(clock.timer.elapsed),
        "slowest": name,
        "slowest_seconds": round(seconds),
        "warned": clock.warned,
    }
    ingest_runs.finish(session, clock.row_id, ingest_runs.OK, counts)


def warning(session: Session, clock: RunClock, now: datetime) -> str | None:
    """At most one line: a run that did not finish, else this run, else the latest slow one, and how many
    more there are. Marks the clock as warned when this run is among them.

    Earlier runs reported: those started after the last sent digest was attempted, and, so that nothing
    falls between two emails, (a) an unfinished run that was too young to judge at that time and (b) the run
    that sent that digest, if it became slow only after building it."""
    last = session.execute(
        select(Run.digest_attempted_at)
        .where(Run.digest_status == DIGEST_SENT, Run.digest_attempted_at.is_not(None))
        .order_by(Run.digest_attempted_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    rows = session.scalars(
        select(IngestRun).where(IngestRun.name == NAME).order_by(IngestRun.started_at.desc()).limit(100)
    ).all()
    unfinished: list[str] = []
    slow: list[str] = []
    for row in rows:
        if row.id == clock.row_id:
            continue
        started = aware(row.started_at)
        when = f"{started.astimezone(IST):%-d %b, %H:%M}"
        if row.status == ingest_runs.RUNNING:
            old_enough = now - started > LIMIT
            if old_enough and (last is None or started > aware(last) - LIMIT):
                unfinished.append(f"The run on {when} did not finish. Find it in the run list: {LOG_URL}")
        elif row.counts.get("seconds", 0) >= SLOW_SECONDS and _unreported(row, last):
            took = _minutes(row.counts["seconds"])
            text = f"The run on {when} took about {took} of its {LIMIT_MINUTES} minutes."
            slow.append(text + _slowest(row.counts.get("slowest"), row.counts.get("slowest_seconds", 0)))
    own: list[str] = []
    if clock.row_id is not None and clock.timer.elapsed >= SLOW_SECONDS:
        clock.warned = True
        used = _minutes(clock.timer.elapsed)
        own.append(
            f"This run used about {used} of its {LIMIT_MINUTES} minutes. A run that reaches {LIMIT_MINUTES} "
            "is stopped and may send no email." + _slowest(*(clock.timer.slowest or (None, 0)))
        )
    found = [*unfinished, *own, *slow]
    if not found:
        return None
    more = len(found) - 1
    return found[0] + (f" (And {more} more slow or unfinished since the last email.)" if more else "")


def _unreported(row: IngestRun, last: datetime | None) -> bool:
    if last is None or aware(row.started_at) > aware(last):
        return True
    sent_it = row.finished_at is not None and aware(row.finished_at) >= aware(last)
    return sent_it and not row.counts.get("warned")


def _slowest(name: str | None, seconds: float) -> str:
    return f" Slowest step: {PLAIN.get(name, name)} ({_minutes(seconds)} min)." if name else ""


def _minutes(seconds: float) -> int:
    return round(seconds / 60)
