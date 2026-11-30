"""Database access for the evals: label pools, labels, stored scores, eval results.

Labels are keyed by (company slug, source job id), never job.id, so they survive a rebuilt database.
Jobs are rebuilt as NormalizedJob through the crawl's own normalizer, so the filter and the ranker
see them exactly as a run would. Only eval_label and eval_result are ever written.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import HttpUrl
from sqlalchemy import Row, Select, delete, exists, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobagent.core.models import NormalizedJob, RawJob
from jobagent.db import repo
from jobagent.db.models import Company, EvalLabel, EvalResult, Job, Ranking, Source
from jobagent.pipeline.normalize import normalize
from jobagent.pipeline.rank import RULE_MODEL

Key = tuple[str, str]  # (company slug, source job id)
RANKED = "ranked"
REJECTED = "rejected"
EVAL = "eval"
NOISE = "noise"


@dataclass(frozen=True)
class StoredJob:
    job_id: int
    job: NormalizedJob  # description_text is the saved one ("" when none was saved)
    platform: str
    tenant: str

    @property
    def key(self) -> Key:
        return (self.job.company_slug, self.job.source_job_id)


@dataclass(frozen=True)
class RankedJob:
    stored: StoredJob
    fit: str
    reason: str


def _jobs() -> Select[Job, str, str, str]:
    return (
        select(Job, Company.slug, Source.platform, Source.tenant)
        .join(Company, Company.id == Job.company_id)
        .join(Source, Source.id == Job.source_id)
    )


def _stored(row: Row[Any] | tuple[Any, ...]) -> StoredJob:
    job, slug, platform, tenant = tuple(row)[:4]
    raw = RawJob(
        source_job_id=job.source_job_id,
        company_slug=slug,
        title=job.title,
        location_raw=job.location_raw,
        url=HttpUrl(job.url),
        posted_at=job.posted_at,
        raw={},
        has_description=job.description_text is not None,
        description_text=job.description_text or "",
        min_yoe=job.min_yoe,
        max_yoe=job.max_yoe,
    )
    return StoredJob(job.id, normalize(raw, source=f"{platform}:{tenant}"), platform, tenant)


def ranked_pool(session: Session, effective_hash: str) -> list[RankedJob]:
    """Active jobs the LLM ranked for this effective profile (rule-score fallbacks left out)."""
    stmt = (
        _jobs()
        .add_columns(Ranking.fit, Ranking.reason)
        .join(Ranking, Ranking.job_id == Job.id)
        .where(
            Ranking.effective_profile_hash == effective_hash,
            Ranking.model != RULE_MODEL,
            Job.status == repo.ACTIVE,
        )
        .order_by(Job.id)
    )
    return [RankedJob(_stored(row), row[4], row[5]) for row in session.execute(stmt)]


def unranked_jobs(session: Session, effective_hash: str) -> list[StoredJob]:
    """Active jobs with no ranking for this effective profile: the filter rejected them (or they
    predate ranking). The caller re-runs the filter to keep only the rejected ones."""
    ranked = exists().where(Ranking.job_id == Job.id, Ranking.effective_profile_hash == effective_hash)
    stmt = _jobs().where(Job.status == repo.ACTIVE, ~ranked).order_by(Job.id)
    return [_stored(row) for row in session.execute(stmt)]


def jobs_for(session: Session, keys: Iterable[Key]) -> dict[Key, StoredJob]:
    wanted = list(keys)
    if not wanted:
        return {}
    stmt = _jobs().where(tuple_(Company.slug, Job.source_job_id).in_(wanted))
    found = (_stored(row) for row in session.execute(stmt))
    return {job.key: job for job in found}


def stored_scores(session: Session, job_ids: Iterable[int], effective_hash: str) -> dict[int, int]:
    """The LLM scores already stored for these jobs (rule-score fallbacks left out)."""
    stmt = select(Ranking.job_id, Ranking.score).where(
        Ranking.job_id.in_(list(job_ids)),
        Ranking.effective_profile_hash == effective_hash,
        Ranking.model != RULE_MODEL,
    )
    return {job_id: score for job_id, score in session.execute(stmt)}


# --- labels --------------------------------------------------------------------------------------


def labels(session: Session) -> dict[Key, EvalLabel]:
    """Every label, read fresh (save_label upserts behind the ORM's back)."""
    stmt = select(EvalLabel).execution_options(populate_existing=True)
    return {(row.company_slug, row.source_job_id): row for row in session.scalars(stmt)}


def save_label(session: Session, key: Key, label: int, shown_as: str) -> tuple[int, str] | None:
    """Store a label (replacing an earlier one for the same job). Returns the earlier (label,
    shown_as), for undo. Flushes, never commits."""
    previous = session.execute(
        select(EvalLabel.label, EvalLabel.shown_as).where(
            EvalLabel.company_slug == key[0], EvalLabel.source_job_id == key[1]
        )
    ).one_or_none()
    stmt = insert(EvalLabel).values(company_slug=key[0], source_job_id=key[1], label=label, shown_as=shown_as)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_eval_label_company_slug_source_job_id",
        set_={"label": stmt.excluded.label, "shown_as": stmt.excluded.shown_as, "labelled_at": func.now()},
    )
    session.execute(stmt)
    return (previous[0], previous[1]) if previous else None


def restore_label(session: Session, key: Key, previous: tuple[int, str] | None) -> None:
    """Undo a save_label: put the earlier label back, or remove the label if there was none."""
    if previous is None:
        session.execute(
            delete(EvalLabel).where(EvalLabel.company_slug == key[0], EvalLabel.source_job_id == key[1])
        )
    else:
        save_label(session, key, *previous)


# --- results -------------------------------------------------------------------------------------


def save_result(
    session: Session,
    *,
    kind: str,
    model: str,
    prompt_hash: str,
    effective_profile_hash: str,
    repeat: int,
    labelled: int,
    relevant: int,
    metrics: Mapping[str, float | None],
    rejected_labelled: int,
    rejected_would_apply: int,
    cost_usd: Decimal | None,
) -> int:
    row = EvalResult(
        kind=kind,
        model=model,
        prompt_hash=prompt_hash,
        effective_profile_hash=effective_profile_hash,
        repeat=repeat,
        labelled=labelled,
        relevant=relevant,
        metrics=dict(metrics),
        rejected_labelled=rejected_labelled,
        rejected_would_apply=rejected_would_apply,
        cost_usd=cost_usd,
    )
    session.add(row)
    session.flush()
    return row.id


def last_result(
    session: Session, kind: str, *, model: str | None = None, repeat: int | None = None
) -> EvalResult | None:
    stmt = select(EvalResult).where(EvalResult.kind == kind)
    if model is not None:
        stmt = stmt.where(EvalResult.model == model)
    if repeat is not None:
        stmt = stmt.where(EvalResult.repeat == repeat)
    return session.scalars(stmt.order_by(EvalResult.id.desc()).limit(1)).first()
