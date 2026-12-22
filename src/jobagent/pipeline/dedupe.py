"""Cross-source dedupe (HLD §7 step 2): the same role listed on two sources is kept once.

Within one source, dedupe is the DB upsert on (company, source_job_id). Here, jobs from DIFFERENT
sources collapse on company + canonical title + country, e.g. a YC listing and the same role on
Ashby. Jobs from the same source are never merged: two Amazon reqs titled "SDE II, Payments" in
Hyderabad are two openings. Jobs with no country are never merged (nothing safe to match on).
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core.models import NormalizedJob, Platform
from jobagent.db.models import Company, Job, Source
from jobagent.db.repo import ACTIVE, STALE
from jobagent.pipeline.normalize import clean_title
from jobagent.pipeline.visa import UNKNOWN, from_yc, stored_countries

DedupeKey = tuple[str, str, str]


def dedupe_key(job: NormalizedJob) -> DedupeKey | None:
    if job.country is None:
        return None
    return (job.company_slug, job.title_canonical.casefold(), job.country)


def collapse_cross_source(jobs: Iterable[NormalizedJob]) -> list[NormalizedJob]:
    """Keep jobs in order, dropping any that duplicate a job from an earlier, different source.

    The first source to list a key owns it, so pass jobs in source-preference order.
    """
    owner: dict[DedupeKey, str] = {}
    kept: list[NormalizedJob] = []
    for job in jobs:
        key = dedupe_key(job)
        if key is None or owner.setdefault(key, job.source) == job.source:
            kept.append(job)
    return kept


# --- YC listings vs company boards (Brick 27) -----------------------------------------------------


@dataclass
class MergeReport:
    """Counts, plus which stored jobs stop counting as new this run (ids and source keys only)."""

    merged: int = 0  # YC jobs matched to a board job this run
    filled: int = 0  # board jobs that got an empty field filled from YC
    not_new: set[int] = field(default_factory=set[int])  # job ids: merged YC rows, boards that inherited
    not_new_keys: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])  # (source, job id)
    merged_keys: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])  # YC rows closed


def stored_key(slug: str, title: str, country: str | None) -> DedupeKey | None:
    """dedupe_key for a stored job (title as displayed: canonicalized here, as normalize does)."""
    if country is None:
        return None
    return (slug, clean_title(title).canonical.casefold(), country)


def merge_yc_duplicates(session: Session, run_id: int) -> MergeReport:
    """Link every YC job that duplicates an active job of the same company's own board (same canonical
    title and country) to it, every run, and fill the board job's empty fields from the YC row.

    - The board job is the one kept: its link, its text, its ranking, its place in the digest. The YC
      row is closed (status stale, merged_into_id = the board job).
    - Filled only where the board job's are empty: the salary (all three fields, never mixed), the
      years, the visa text and, when the board's label is Unknown, the label YC's visa field gives.
      Never first_seen, status or anything that decides "new" or "emailed".
    - A YC job seen before the board job (the board was found later): the board job takes the YC
      row's first-seen run, so it is not new; the "already emailed" check follows merged_into_id.
    merged_into_id is never cleared: if the board job goes and YC still lists the role, the YC row is
    active again but still linked, so a role already emailed as the board job is not emailed again.
    Same-source pairs are never merged (YC is matched to boards only); jobs without a country never.
    Flushes, never commits."""
    report = MergeReport()
    yc_companies = (
        select(Job.company_id)
        .join(Source, Source.id == Job.source_id)
        .where(Source.platform == Platform.YC.value)
        .distinct()
    )
    rows = session.execute(
        select(Job, Company.slug, Source.platform, Source.tenant)
        .join(Source, Source.id == Job.source_id)
        .join(Company, Company.id == Job.company_id)
        .where(Job.company_id.in_(yc_companies))
        .order_by(Job.id)
    ).all()
    boards: dict[DedupeKey, tuple[Job, str]] = {}
    yc_rows: list[tuple[Job, str, DedupeKey]] = []
    for job, slug, platform, tenant in rows:
        key = stored_key(slug, job.title, job.country)
        if key is None:
            continue
        if platform == Platform.YC.value:
            if job.status == ACTIVE or job.merged_into_id is not None:
                yc_rows.append((job, f"{platform}:{tenant}", key))
        elif job.status == ACTIVE:
            boards.setdefault(key, (job, f"{platform}:{tenant}"))
    for yc, yc_source, key in yc_rows:
        found = boards.get(key)
        if found is None:
            continue
        board, board_source = found
        if yc.status == ACTIVE:
            report.merged += 1
        yc.status = STALE
        yc.merged_into_id = board.id
        if yc.first_seen_run_id == run_id:
            report.not_new.add(yc.id)
        report.merged_keys.add((yc_source, yc.source_job_id))
        if _older(yc, board):
            if board.first_seen_run_id == run_id:
                report.not_new.add(board.id)
                report.not_new_keys.add((board_source, board.source_job_id))
            board.first_seen_run_id = yc.first_seen_run_id
            board.first_seen = min(board.first_seen, yc.first_seen)
        report.filled += _fill(board, yc)
    session.flush()
    return report


def _older(yc: Job, board: Job) -> bool:
    return (
        yc.first_seen_run_id is not None
        and board.first_seen_run_id is not None
        and yc.first_seen_run_id < board.first_seen_run_id
    )


def _fill(board: Job, yc: Job) -> bool:
    """Fill the board job's empty fields from the YC row; True when anything changed."""
    changed = False
    no_salary = board.salary_min is None and board.salary_max is None and board.salary_currency is None
    if no_salary and None not in (yc.salary_min, yc.salary_max, yc.salary_currency):
        board.salary_min, board.salary_max = yc.salary_min, yc.salary_max
        board.salary_currency = yc.salary_currency
        changed = True
    if board.min_yoe is None and board.max_yoe is None and yc.min_yoe is not None:
        board.min_yoe, board.max_yoe = yc.min_yoe, yc.max_yoe
        changed = True
    if board.visa_text is None and yc.visa_text is not None:
        board.visa_text = yc.visa_text
        changed = True
    label = from_yc(yc.visa_text, stored_countries(board.country, board.location_raw))
    if label is not None and board.visa_label in (None, UNKNOWN) and board.visa_label != label:
        board.visa_label = label
        changed = True
    return changed
