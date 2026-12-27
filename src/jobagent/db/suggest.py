"""What the take-your-shot suggester (pipeline/suggest) reads and writes: candidate companies, their
recent signals and jobs, and the per-company LLM fit cache (company_fit).

Functions take a Session and never commit. Nothing here logs: callers log counts only.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, delete, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.core.models import Tier
from jobagent.db import digest_items, outreach, repo
from jobagent.db.models import Company, CompanyFit, Job, Outreach, Ranking, Signal

MIN_TEAM = 3
MAX_TEAM = 150
CONFIRMED = "confirmed"


@dataclass(frozen=True)
class CandidateCompany:
    id: int
    slug: str
    name: str
    niche: str | None
    one_liner: str | None
    team_size: int | None
    yc_batch: str | None
    regions: tuple[str, ...]
    is_hiring: bool | None = None


@dataclass(frozen=True)
class RecentSignal:
    id: int
    kind: str
    occurred_at: datetime
    detail: str | None


@dataclass(frozen=True)
class OpenJob:
    """An active, unmerged job of a candidate. Its title is private to the prompt: never logged."""

    title: str
    country: str | None
    location_raw: str
    visa_label: str | None
    ranked: bool  # has a ranking (any profile): it passed my filter when ranked


@dataclass(frozen=True)
class CachedFit:
    company_id: int
    effective_profile_hash: str
    model: str
    fit: int
    why_you: str
    angle: str
    signal_watermark: int
    scored_at: datetime
    prompt_hash: str = ""


def candidates(session: Session, *, now: datetime) -> list[CandidateCompany]:
    """Confirmed T1_STARTUP companies of MIN_TEAM-MAX_TEAM people (or unknown size), with no open
    outreach row and not cooling off. Companies without any opening count. Ordered by id.

    A company under MIN_TEAM people comes back only when YC says it is hiring or it has an active,
    unmerged job; pipeline/suggest keeps it only when hiring or one of those jobs is engineering."""
    excluded = outreach.open_company_ids(session) | outreach.cooling_off(session, aware(now, "now"))
    active_job = exists().where(
        Job.company_id == Company.id, Job.status == repo.ACTIVE, Job.merged_into_id.is_(None)
    )
    tiny = and_(Company.team_size < MIN_TEAM, or_(Company.is_hiring.is_(True), active_job))
    stmt = (
        select(Company)
        .where(
            Company.tier == Tier.T1_STARTUP.value,
            Company.review_status == CONFIRMED,
            or_(Company.team_size.is_(None), Company.team_size.between(MIN_TEAM, MAX_TEAM), tiny),
        )
        .order_by(Company.id)
    )
    return [
        CandidateCompany(
            id=c.id,
            slug=c.slug,
            name=c.name,
            niche=c.niche,
            one_liner=c.one_liner,
            team_size=c.team_size,
            yc_batch=c.yc_batch,
            regions=tuple(c.regions or ()),
            is_hiring=c.is_hiring,
        )
        for c in session.scalars(stmt)
        if c.id not in excluded
    ]


def recent_signals(
    session: Session, company_ids: Iterable[int], *, since: datetime
) -> dict[int, list[RecentSignal]]:
    """Each company's signals that occurred at or after `since`, newest first."""
    ids = list(company_ids)
    if not ids:
        return {}
    stmt = (
        select(Signal.id, Signal.company_id, Signal.kind, Signal.occurred_at, Signal.detail)
        .where(Signal.company_id.in_(ids), Signal.occurred_at >= aware(since, "since"))
        .order_by(Signal.occurred_at.desc(), Signal.id.desc())
    )
    found: dict[int, list[RecentSignal]] = defaultdict(list)
    for r in session.execute(stmt):
        found[r.company_id].append(RecentSignal(r.id, r.kind, r.occurred_at, r.detail))
    return dict(found)


def signal_watermarks(session: Session, company_ids: Iterable[int]) -> dict[int, int]:
    """Each company's highest signal id ever (absent: no signal yet)."""
    ids = list(company_ids)
    if not ids:
        return {}
    stmt = select(Signal.company_id, func.max(Signal.id).label("top")).where(Signal.company_id.in_(ids))
    return {r.company_id: int(r.top) for r in session.execute(stmt.group_by(Signal.company_id))}


def open_jobs(session: Session, company_ids: Iterable[int]) -> dict[int, list[OpenJob]]:
    """Each company's active, unmerged jobs, oldest first, each marked ranked when it has any ranking
    (the ranker only ranks filter survivors). Any profile's ranking counts, so a profile change (new
    overrides) does not hide a company's roles until the next run has ranked them again."""
    ids = list(company_ids)
    if not ids:
        return {}
    ranked = exists().where(Ranking.job_id == Job.id)
    stmt = (
        select(
            Job.company_id, Job.title, Job.country, Job.location_raw, Job.visa_label, ranked.label("ranked")
        )
        .where(Job.company_id.in_(ids), Job.status == repo.ACTIVE, Job.merged_into_id.is_(None))
        .order_by(Job.company_id, Job.id)
    )
    found: dict[int, list[OpenJob]] = defaultdict(list)
    for r in session.execute(stmt):
        found[r.company_id].append(OpenJob(r.title, r.country, r.location_raw, r.visa_label, bool(r.ranked)))
    return dict(found)


def cached_fits(session: Session, company_ids: Iterable[int]) -> dict[int, CachedFit]:
    ids = list(company_ids)
    if not ids:
        return {}
    rows = session.scalars(select(CompanyFit).where(CompanyFit.company_id.in_(ids)))
    return {
        r.company_id: CachedFit(
            r.company_id,
            r.effective_profile_hash,
            r.model,
            r.fit,
            r.why_you,
            r.angle,
            r.signal_watermark,
            r.scored_at,
            r.prompt_hash,
        )
        for r in rows
    }


def save_fits(session: Session, fits: Sequence[CachedFit]) -> None:
    """Insert or replace each company's cached fit."""
    for fit in fits:
        values: Mapping[str, object] = {
            "company_id": fit.company_id,
            "effective_profile_hash": fit.effective_profile_hash,
            "model": fit.model,
            "fit": fit.fit,
            "why_you": fit.why_you,
            "angle": fit.angle,
            "signal_watermark": fit.signal_watermark,
            "scored_at": aware(fit.scored_at, "scored_at"),
            "prompt_hash": fit.prompt_hash,
        }
        stmt = insert(CompanyFit).values(**values)
        update = {k: stmt.excluded[k] for k in values if k != "company_id"}
        session.execute(stmt.on_conflict_do_update(index_elements=[CompanyFit.company_id], set_=update))
    session.flush()


def latest_effective_hash(session: Session) -> str | None:
    """The effective profile hash of the newest ranking (the last run's profile), or None."""
    stmt = select(Ranking.effective_profile_hash).where(
        Ranking.effective_profile_hash != repo.NO_PROFILE_HASH
    )
    stmt = stmt.order_by(Ranking.ranked_at.desc(), Ranking.id.desc())
    return session.scalars(stmt.limit(1)).first()


@dataclass(frozen=True)
class TodaySuggestion:
    """For the local --show only: name, niche and score_json (why_you, angle) are never logged."""

    outreach_id: int
    status: str
    company_slug: str
    company_name: str
    niche: str | None
    score: Mapping[str, object]


def suggestions_since(session: Session, since: datetime) -> list[TodaySuggestion]:
    """Rows the suggester created at or after `since` (any status now), best score first."""
    stmt = (
        select(Outreach.id, Outreach.status, Outreach.score_json, Company.slug, Company.name, Company.niche)
        .join(Company, Company.id == Outreach.company_id)
        .where(Outreach.created_at >= aware(since, "since"), outreach.from_suggester())
        .order_by(Outreach.id)
    )
    rows = [
        TodaySuggestion(r.id, r.status, r.slug, r.name, r.niche, dict(r.score_json or {}))
        for r in session.execute(stmt)
    ]
    return sorted(rows, key=lambda s: (-float(str(s.score.get("final", 0))), s.outreach_id))


def has_prompt_hash(session: Session) -> bool:
    """Whether migration 0016 (company_fit.prompt_hash) is applied to this database."""
    stmt = text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'company_fit' AND column_name = 'prompt_hash'"
    )
    return session.execute(stmt).first() is not None


def unshown_suggestions(session: Session) -> list[int]:
    """Ids of suggester rows still "suggested" that nothing ever touched (last action = creation)
    that no digest has shown (one that failed to send does not count): safe to remove."""
    shown = digest_items.companies_shown(session)
    stmt = (
        select(Outreach.id, Outreach.company_id, Outreach.created_at)
        .where(
            outreach.from_suggester(),
            Outreach.status == outreach.SUGGESTED,
            Outreach.last_action_at == Outreach.created_at,
        )
        .order_by(Outreach.id)
    )
    return [
        r.id
        for r in session.execute(stmt)
        if not digest_items.suggestion_shown(shown, r.company_id, r.created_at)
    ]


def delete_outreach(session: Session, ids: Sequence[int]) -> int:
    if not ids:
        return 0
    result = session.execute(delete(Outreach).where(Outreach.id.in_(list(ids))))
    session.flush()
    return int(getattr(result, "rowcount", 0) or 0)
