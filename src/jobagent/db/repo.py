"""Small repository functions over the job store.

Every function takes a Session and never commits: the caller owns the transaction, so one run
can be committed (or rolled back) as a unit.
"""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    Boolean,
    CursorResult,
    Executable,
    Integer,
    bindparam,
    case,
    column,
    func,
    select,
    tuple_,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB, Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.core.models import NormalizedJob, Platform
from jobagent.db import signals
from jobagent.db.models import Company, CvProfile, DeadLetter, Job, Ranking, Run, Source

JobKey = tuple[str, str]  # (company slug, source job id): a job's identity across runs

ACTIVE = "active"
STALE = "stale"
CONFIRMED = "confirmed"
UNREVIEWED = "unreviewed"
YC = "yc"
REGISTRY = "registry"
_BATCH = 500  # rows per INSERT, well under Postgres' 65,535 bind-parameter limit
_MAX_ERROR = 500
_CUSTOM_PLATFORMS = frozenset({Platform.AMAZON, Platform.CUSTOM})  # in-house sites, one company each


def upsert_jobs(
    session: Session,
    *,
    run_id: int,
    source_id: int,
    jobs: Sequence[NormalizedJob],
    complete: bool,
    raw_sample: Mapping[str, Any] | None = None,
    keep_posted_at: bool = False,
) -> set[int]:
    """Insert or refresh jobs for one source; return the ids of jobs first seen in this run.

    Existing jobs get last_seen/last_seen_run_id refreshed, missed_runs reset and status set
    back to active. When `complete` is True the batch is the source's full listing, so active
    jobs of this source that are missing from it get missed_runs + 1 (see mark_stale).
    An empty complete batch is NOT counted: a source returning nothing is more likely broken
    than empty, and must not mark every job stale.
    `raw_sample` (one listing as the source sent it) is kept on the Source for debugging.
    `keep_posted_at`: the source's date is approximate (YC's "28 days"), so the first one is kept;
    otherwise a newer date replaces it.
    """
    company_id = session.execute(select(Source.company_id).where(Source.id == source_id)).scalar_one()
    unique = list({job.source_job_id: job for job in reversed(jobs)}.values())[::-1]  # first wins
    seen: set[int] = set()
    new: set[int] = set()
    # Years are refreshed only from listings that carried a description; a listing without one
    # says nothing about them, so the stored values stay. Hence two statements (set_ differs).
    with_text = [job for job in unique if job.has_description]
    without_text = [job for job in unique if not job.has_description]
    for group, refresh_years in ((with_text, True), (without_text, False)):
        for start in range(0, len(group), _BATCH):
            rows = [_row(job, company_id, source_id, run_id) for job in group[start : start + _BATCH]]
            stmt = _upsert_statement(
                rows, run_id, refresh_years=refresh_years, keep_posted_at=keep_posted_at
            ).returning(Job.id, Job.first_seen_run_id)
            for job_id, first_seen_run_id in session.execute(stmt):
                seen.add(job_id)
                if first_seen_run_id == run_id:
                    new.add(job_id)
    if raw_sample is not None:
        session.execute(update(Source).where(Source.id == source_id).values(raw_sample=dict(raw_sample)))
    if complete and seen:
        session.execute(
            update(Job)
            .where(Job.source_id == source_id, Job.status == ACTIVE, Job.id.not_in(seen))
            .values(missed_runs=Job.missed_runs + 1)
        )
    return new


def _upsert_statement(
    rows: list[dict[str, Any]], run_id: int, *, refresh_years: bool, keep_posted_at: bool
) -> Insert:
    """The one job upsert, used by upsert_jobs and upsert_job_batches. An existing job keeps its id, source
    and first-seen run: "new" means first_seen_run_id is this run."""
    stmt = pg_insert(Job).values(rows)
    # Years and the description hash refresh only from listings that carried a description.
    years = (
        {
            "min_yoe": stmt.excluded.min_yoe,
            "max_yoe": stmt.excluded.max_yoe,
            "description_hash": stmt.excluded.description_hash,
            "visa_label": stmt.excluded.visa_label,
        }
        if refresh_years
        # no description: the stored label (perhaps from a full posting) is kept
        else {"visa_label": func.coalesce(Job.visa_label, stmt.excluded.visa_label)}
    )
    return stmt.on_conflict_do_update(
        constraint="uq_job_company_id_source_job_id",
        set_={
            "title": stmt.excluded.title,
            "location_raw": stmt.excluded.location_raw,
            "country": stmt.excluded.country,
            "city": stmt.excluded.city,
            **years,
            "url": stmt.excluded.url,
            "workplace_type": stmt.excluded.workplace_type,
            "pay_text": stmt.excluded.pay_text,
            "secondary_locations": stmt.excluded.secondary_locations,
            "visa_text": stmt.excluded.visa_text,
            "salary_min": stmt.excluded.salary_min,
            "salary_max": stmt.excluded.salary_max,
            "salary_currency": stmt.excluded.salary_currency,
            "posted_at": (
                func.coalesce(Job.posted_at, stmt.excluded.posted_at)
                if keep_posted_at
                else func.coalesce(stmt.excluded.posted_at, Job.posted_at)
            ),
            "last_seen": func.now(),
            "last_seen_run_id": run_id,
            "missed_runs": 0,
            "status": ACTIVE,
        },
    )


@dataclass(frozen=True)
class JobBatch:
    """One source's fetched listing, to be stored together with others (upsert_job_batches)."""

    source_id: int
    company_id: int
    jobs: Sequence[NormalizedJob]
    complete: bool  # the full listing: see upsert_jobs
    ok: bool  # the source answered: its failure count resets
    raw_sample: Mapping[str, Any] | None = None


def upsert_job_batches(
    session: Session,
    *,
    run_id: int,
    batches: Sequence[JobBatch],
    crawled_at: datetime,
    keep_posted_at: bool = False,
) -> dict[int, set[int]]:
    """upsert_jobs for several sources in a few statements, with their crawl state (raw_sample, first crawl
    run, last_crawled_at, failure count). Returns source id -> ids of jobs first seen in this run.

    Each company at most once: returned rows are matched to their batch by company, since an existing job
    keeps the source that first listed it."""
    by_company = {batch.company_id: batch for batch in batches}
    if len(by_company) != len(batches):
        raise ValueError("a company may appear only once in a group of batches")
    rows: dict[bool, list[dict[str, Any]]] = {True: [], False: []}  # by: the listing had a description
    for batch in batches:
        unique = list({job.source_job_id: job for job in reversed(batch.jobs)}.values())[::-1]  # first wins
        for job in unique:
            rows[job.has_description].append(_row(job, batch.company_id, batch.source_id, run_id))
    seen: dict[int, set[int]] = {batch.source_id: set() for batch in batches}
    new: dict[int, set[int]] = {batch.source_id: set() for batch in batches}
    for refresh_years, group in rows.items():
        for start in range(0, len(group), _BATCH):
            stmt = _upsert_statement(
                group[start : start + _BATCH],
                run_id,
                refresh_years=refresh_years,
                keep_posted_at=keep_posted_at,
            ).returning(Job.id, Job.company_id, Job.first_seen_run_id)
            for job_id, company_id, first_seen_run_id in session.execute(stmt):
                source_id = by_company[company_id].source_id
                seen[source_id].add(job_id)
                if first_seen_run_id == run_id:
                    new[source_id].add(job_id)
    _count_missed(session, {b.source_id: seen[b.source_id] for b in batches if b.complete})
    _record_crawls(session, run_id, batches, crawled_at)
    return new


def _count_missed(session: Session, seen: Mapping[int, set[int]]) -> None:
    """missed_runs + 1 for active jobs missing from their source's full listing (an empty listing never
    counts, as in upsert_jobs)."""
    listed = {source_id: ids for source_id, ids in seen.items() if ids}
    if not listed:
        return
    session.execute(
        update(Job)
        .where(
            Job.source_id.in_(listed),
            Job.status == ACTIVE,
            Job.id.not_in(set().union(*listed.values())),
        )
        .values(missed_runs=Job.missed_runs + 1)
    )


def _record_crawls(session: Session, run_id: int, batches: Sequence[JobBatch], crawled_at: datetime) -> None:
    """The sources' crawl state in one UPDATE (not one per source: each would be a round trip)."""
    state = values(
        column("id", Integer), column("ok", Boolean), column("sampled", Boolean), column("sample", JSONB)
    ).data([(b.source_id, b.ok, b.raw_sample is not None, dict(b.raw_sample or {})) for b in batches])
    crawl = state.alias("crawl")
    session.execute(
        update(Source)
        .where(Source.id == crawl.c.id)
        .values(
            last_crawled_at=crawled_at,
            failed_runs=case((crawl.c.ok, 0), else_=Source.failed_runs),
            first_crawl_run_id=func.coalesce(Source.first_crawl_run_id, run_id),
            raw_sample=case((crawl.c.sampled, crawl.c.sample), else_=Source.raw_sample),
        )
        .execution_options(synchronize_session=False)
    )


def known_job_ids(session: Session, source_id: int) -> frozenset[str]:
    """Every stored job id of a source (any status): paged sources stop at a page of these."""
    rows = session.execute(select(Job.source_job_id).where(Job.source_id == source_id)).scalars()
    return frozenset(rows)


def known_job_ids_by_source(session: Session, source_ids: Sequence[int]) -> dict[int, frozenset[str]]:
    """known_job_ids for many sources in one query (every id asked for is a key)."""
    known: dict[int, set[str]] = {source_id: set() for source_id in source_ids}
    if known:
        rows = session.execute(select(Job.source_id, Job.source_job_id).where(Job.source_id.in_(known)))
        for source_id, job_id in rows:
            known[source_id].add(job_id)
    return {source_id: frozenset(ids) for source_id, ids in known.items()}


def backfilled_by_source(session: Session, source_ids: Sequence[int]) -> dict[int, frozenset[str]]:
    """backfilled_queries for many sources in one query."""
    if not source_ids:
        return {}
    rows = session.execute(select(Source.id, Source.crawl_state).where(Source.id.in_(source_ids)))
    return {r.id: frozenset(r.crawl_state.get("backfilled", [])) for r in rows}


def company_ids_of(session: Session, source_ids: Sequence[int]) -> dict[int, int]:
    """source id -> company id."""
    rows = session.execute(select(Source.id, Source.company_id).where(Source.id.in_(source_ids)))
    return {r.id: r.company_id for r in rows}


def backfilled_queries(session: Session, source_id: int) -> frozenset[str]:
    """Query keys of a paged source that have completed one full pass (see QueryLedger)."""
    state = session.execute(select(Source.crawl_state).where(Source.id == source_id)).scalar_one()
    return frozenset(state.get("backfilled", []))


def save_backfilled(session: Session, source_id: int, keys: Iterable[str]) -> None:
    """Replace the set of backfilled query keys (other crawl_state fields are kept)."""
    source = session.get_one(Source, source_id)
    source.crawl_state = {**source.crawl_state, "backfilled": sorted(set(keys))}
    session.flush()


def _source_kind(platform: Platform) -> str:
    if platform is Platform.EMAIL_ALERT:
        return "email_alert"
    return "custom" if platform in _CUSTOM_PLATFORMS else "platform"


SourceRef = tuple[str, str, str]  # (company slug, platform, tenant)


def sync_registry(session: Session, companies: Iterable[core.Company]) -> dict[SourceRef, int]:
    """Upsert registry companies and their sources; return source ids by (slug, platform, tenant).

    Registry fields (name, tier, flags, source config, status) always win over the DB copy, and a
    registry company is confirmed (I put it there). source_list keeps where a company was first
    found (e.g. "yc"). Nothing is deleted: a company or source removed from the YAML keeps its rows.
    """
    ids: dict[SourceRef, int] = {}
    for company in companies:
        stmt = pg_insert(Company).values(
            slug=company.slug,
            name=company.name,
            tier=company.tier.value,
            source_list=REGISTRY,
            india_presence=company.india_presence,
            europe_presence=company.europe_presence,
            us_transfer_path=company.us_transfer_path,
            review_status=CONFIRMED,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_company_slug",
            set_={
                "name": stmt.excluded.name,
                "tier": stmt.excluded.tier,
                "review_status": CONFIRMED,
                "india_presence": stmt.excluded.india_presence,
                "europe_presence": stmt.excluded.europe_presence,
                "us_transfer_path": stmt.excluded.us_transfer_path,
            },
        ).returning(Company.id)
        company_id = session.execute(stmt).scalar_one()
        for config in company.sources:
            source_stmt = pg_insert(Source).values(
                company_id=company_id,
                kind=_source_kind(config.platform),
                platform=config.platform.value,
                tenant=config.tenant,
                tenant_config=dict(config.extra),
                status=config.status.value,
                blocked_reason=config.blocked_reason,
            )
            source_stmt = source_stmt.on_conflict_do_update(
                constraint="uq_source_company_id_platform_tenant",
                set_={
                    "kind": source_stmt.excluded.kind,
                    "tenant_config": source_stmt.excluded.tenant_config,
                    "status": source_stmt.excluded.status,
                    "blocked_reason": source_stmt.excluded.blocked_reason,
                },
            ).returning(Source.id)
            ids[(company.slug, config.platform.value, config.tenant)] = session.execute(
                source_stmt
            ).scalar_one()
    return ids


# Outcomes of upsert_yc_companies (counts only, for the ingestion report).
YC_NEW = "new"
YC_REFRESHED = "refreshed"
YC_UPGRADED = "upgraded"  # was unreviewed: now confirmed T1_STARTUP
YC_TIER_KEPT = "tier_kept"  # confirmed with another tier (set by hand): tier and status untouched
YC_IN_REGISTRY = "in_registry"  # a companies.yaml company: not touched at all
_YC_FIELDS = ("website", "one_liner", "yc_batch", "team_size", "is_hiring", "hq_location", "niche")


@dataclass(frozen=True)
class YcDetails:
    """What the YC directory says about one company."""

    slug: str
    name: str
    website: str | None = None
    one_liner: str | None = None
    yc_batch: str | None = None
    team_size: int | None = None
    hq_location: str | None = None
    niche: str | None = None
    regions: Sequence[str] = ()
    is_hiring: bool | None = None


def upsert_yc_companies(
    session: Session, found: Sequence[YcDetails], *, registry_slugs: AbstractSet[str]
) -> list[str]:
    """Upsert companies from the YC directory; returns the outcome of each (YC_* above), in order. A
    handful of statements for any number of companies: one round trip each took 5 minutes for 790.

    Tier rules (CLAUDE.md "Tiers", HLD §4):
    - in companies.yaml (registry_slugs), or a row first added by the registry: never touched;
    - new: confirmed T1_STARTUP, source_list "yc";
    - unreviewed (a suggested tier, not mine): upgraded to confirmed T1_STARTUP;
    - confirmed with another tier (I changed it): tier and status kept;
    - details (regions and is_hiring too): refreshed daily on rows the YC directory added (team size
      grows, hiring starts and stops); on other rows only empty fields are filled.
    """
    rows = companies_by_slug(session, [d.slug for d in found])
    outcomes: list[str] = []
    touched: list[Company] = []
    hiring_changed: list[Company] = []
    for details in found:
        company = rows.get(details.slug)
        outcome = yc_outcome(company, details.slug, registry_slugs)
        outcomes.append(outcome)
        if outcome == YC_IN_REGISTRY:
            continue
        if company is None:
            company = rows[details.slug] = _new_yc_company(details)
            session.add(company)
        else:
            was_hiring = company.is_hiring
            _refresh_yc_company(company, details, upgrade=outcome == YC_UPGRADED)
            if None not in (was_hiring, company.is_hiring) and company.is_hiring != was_hiring:
                hiring_changed.append(company)
        touched.append(company)
    session.flush()
    signals.record_team_sizes(session, {c.id: c.team_size for c in touched if c.team_size is not None})
    if hiring_changed:
        _reactivate_yc_pages(session, [c.id for c in hiring_changed])
    return outcomes


def _yc_fields(details: YcDetails) -> dict[str, Any]:
    return {name: getattr(details, name) for name in _YC_FIELDS}


def _yc_regions(details: YcDetails) -> list[str]:
    return sorted({r[:60] for r in details.regions if r})


def _new_yc_company(details: YcDetails) -> Company:
    return Company(
        slug=details.slug,
        name=details.name,
        tier=core.Tier.T1_STARTUP.value,
        source_list=YC,
        review_status=CONFIRMED,
        regions=_yc_regions(details),
        **_yc_fields(details),
    )


def _refresh_yc_company(company: Company, details: YcDetails, *, upgrade: bool) -> None:
    refresh = company.source_list == YC
    if refresh:
        company.name = details.name
    for name, value in _yc_fields(details).items():
        if value is not None and (refresh or getattr(company, name) is None):
            setattr(company, name, value)
    regions = _yc_regions(details)
    if regions and (refresh or not company.regions):
        company.regions = regions
    if upgrade:
        company.tier = core.Tier.T1_STARTUP.value
        company.review_status = CONFIRMED


def upsert_yc_company(
    session: Session, *, registry_slugs: AbstractSet[str], slug: str, name: str, **details: Any
) -> str:
    """One company (YcDetails fields as keywords): see upsert_yc_companies."""
    found = YcDetails(slug=slug, name=name, **details)
    return upsert_yc_companies(session, [found], registry_slugs=registry_slugs)[0]


def reactivate_yc_page(session: Session, company_id: int) -> int:
    """The company's hiring changed: a YC jobs page stopped after repeated 404s (db/yc_jobs) is
    fetched again. Returns the number of sources reactivated."""
    return _reactivate_yc_pages(session, [company_id])


def _reactivate_yc_pages(session: Session, company_ids: Sequence[int]) -> int:
    result = session.execute(
        update(Source)
        .where(
            Source.company_id.in_(company_ids),
            Source.platform == core.Platform.YC.value,
            Source.status == STALE,
        )
        .values(status=ACTIVE, failed_runs=0)
        .returning(Source.id)
    )
    return len(result.all())


def yc_outcome(company: Company | None, slug: str, registry_slugs: AbstractSet[str]) -> str:
    """What a YC find does to this company (the decision of upsert_yc_companies, without writing)."""
    if slug in registry_slugs or (company is not None and company.source_list == REGISTRY):
        return YC_IN_REGISTRY
    if company is None:
        return YC_NEW
    if company.review_status == UNREVIEWED:
        return YC_UPGRADED
    if company.tier != core.Tier.T1_STARTUP.value:
        return YC_TIER_KEPT
    return YC_REFRESHED


def companies_by_slug(session: Session, slugs: Sequence[str]) -> dict[str, Company]:
    """Existing companies with these slugs (read only)."""
    if not slugs:
        return {}
    rows = session.execute(select(Company).where(Company.slug.in_(set(slugs)))).scalars()
    return {company.slug: company for company in rows}


def add_discovered_company(
    session: Session,
    *,
    slug: str,
    name: str,
    source_list: str,
    suggested_tier: core.Tier,
    website: str | None = None,
    one_liner: str | None = None,
    hq_location: str | None = None,
    niche: str | None = None,
    yc_batch: str | None = None,
    team_size: int | None = None,
) -> int:
    """Add a company the agent found (not in companies.yaml). Tier policy (CLAUDE.md "Tiers"):
    YC-sourced -> T1_STARTUP, confirmed; anything else -> the suggested tier, unreviewed.
    If the slug exists, empty fields are filled, and:
    - the YC source finding an UNREVIEWED company upgrades it to confirmed T1_STARTUP;
    - a confirmed company (registry, YC, or confirmed by me) keeps its tier and status: never
      downgraded, never touched. Registry companies are always confirmed (sync_registry).
    source_list keeps where the company was first found. Returns the company id."""
    is_yc = source_list == YC
    stmt = pg_insert(Company).values(
        slug=slug,
        name=name,
        tier=core.Tier.T1_STARTUP.value if is_yc else suggested_tier.value,
        review_status=CONFIRMED if is_yc else UNREVIEWED,
        source_list=source_list,
        website=website,
        one_liner=one_liner,
        hq_location=hq_location,
        niche=niche,
        yc_batch=yc_batch,
        team_size=team_size,
    )
    fill = ("source_list", "website", "one_liner", "hq_location", "niche", "yc_batch", "team_size")
    set_: dict[str, Any] = {
        name: func.coalesce(getattr(Company, name), getattr(stmt.excluded, name)) for name in fill
    }
    if is_yc:  # upgrade an unreviewed company; a confirmed one keeps everything
        unreviewed = Company.review_status == UNREVIEWED
        set_["tier"] = case((unreviewed, core.Tier.T1_STARTUP.value), else_=Company.tier)
        set_["review_status"] = case((unreviewed, CONFIRMED), else_=Company.review_status)
    stmt = stmt.on_conflict_do_update(constraint="uq_company_slug", set_=set_).returning(Company.id)
    return session.execute(stmt).scalar_one()


def confirm_company(session: Session, slug: str, tier: core.Tier) -> None:
    """I confirmed an unreviewed company, with its tier."""
    stmt = update(Company).where(Company.slug == slug).values(tier=tier.value, review_status=CONFIRMED)
    if _rowcount(session, stmt) == 0:
        raise KeyError(f"no company {slug!r}")


def unreviewed_companies(session: Session) -> Sequence[Company]:
    """For the digest's Unreviewed section (the only place they appear)."""
    stmt = select(Company).where(Company.review_status == UNREVIEWED).order_by(Company.id)
    return session.scalars(stmt).all()


def start_run(session: Session) -> int:
    run = Run()
    session.add(run)
    session.flush()
    return run.id


def finish_run(
    session: Session,
    run_id: int,
    counts: Mapping[str, Mapping[str, int]],
    *,
    emailed_job_ids: Iterable[int] = (),
    cost_usd: Decimal | None = None,
) -> None:
    """Close a run with per-source counts (numbers only: logs and this table hold no job text)."""
    values: dict[str, Any] = {
        "finished_at": func.now(),
        "per_source_counts": {source: dict(c) for source, c in counts.items()},
        "emailed_job_ids": sorted(set(emailed_job_ids)),
    }
    if cost_usd is not None:
        values["cost_usd"] = cost_usd
    if _rowcount(session, update(Run).where(Run.id == run_id).values(**values)) != 1:
        raise LookupError(f"run {run_id} not found")


def record_dead_letter(session: Session, *, run_id: int, source_id: int, error: str) -> int:
    """Store a failed fetch for later inspection. `error` must be a short message, never a body."""
    letter = DeadLetter(run_id=run_id, source_id=source_id, error=error[:_MAX_ERROR])
    session.add(letter)
    session.flush()
    return letter.id


def mark_stale(session: Session, missed_runs: int = 3) -> int:
    """Mark active jobs missing from `missed_runs` complete crawls in a row as stale; return count."""
    return _rowcount(
        session, update(Job).where(Job.status == ACTIVE, Job.missed_runs >= missed_runs).values(status=STALE)
    )


def _row(job: NormalizedJob, company_id: int, source_id: int, run_id: int) -> dict[str, Any]:
    return {
        "company_id": company_id,
        "source_id": source_id,
        "source_job_id": job.source_job_id,
        "title": job.title,
        "location_raw": job.location_raw,
        "country": job.country,
        "city": job.city,
        "min_yoe": job.min_yoe,
        "max_yoe": job.max_yoe,
        "description_hash": description_hash(job.description_text),
        "url": str(job.url),
        "posted_at": job.posted_at,
        "workplace_type": job.workplace_type,
        "pay_text": job.pay_text,
        "secondary_locations": job.secondary_locations or None,
        "visa_label": job.visa_label,
        "visa_text": job.visa_text,
        "salary_min": job.salary.min if job.salary else None,
        "salary_max": job.salary.max if job.salary else None,
        "salary_currency": job.salary.currency if job.salary else None,
        "first_seen_run_id": run_id,
        "last_seen_run_id": run_id,
    }


def _rowcount(session: Session, stmt: Executable) -> int:
    """Rows affected by an UPDATE/DELETE (session.execute is typed as Result; it is a CursorResult)."""
    return cast(CursorResult[Any], session.execute(stmt)).rowcount


def latest_cv_profile(session: Session) -> CvProfile | None:
    """The newest stored profile (highest id), or None before the first build."""
    return session.scalars(select(CvProfile).order_by(CvProfile.id.desc()).limit(1)).first()


def add_cv_profile(session: Session, *, key: str, model: str, profile_json: Mapping[str, Any]) -> int:
    """Store a new profile version and return its id (the profile version)."""
    row = CvProfile(hash=key, model=model, profile_json=dict(profile_json))
    session.add(row)
    session.flush()
    return row.id


# --- ranking -------------------------------------------------------------------------------------


def job_ids_for(session: Session, keys: Iterable[JobKey]) -> dict[JobKey, tuple[int, str]]:
    """(company slug, source job id) -> (job id, status) for the jobs that exist."""
    wanted = list(dict.fromkeys(keys))
    found: dict[JobKey, tuple[int, str]] = {}
    for start in range(0, len(wanted), _BATCH):
        chunk = wanted[start : start + _BATCH]
        rows = session.execute(
            select(Company.slug, Job.source_job_id, Job.id, Job.status)
            .join(Company, Company.id == Job.company_id)
            .where(tuple_(Company.slug, Job.source_job_id).in_(chunk))
        )
        for slug, source_job_id, job_id, status in rows:
            found[(slug, source_job_id)] = (job_id, status)
    return found


def description_hash(text: str | None) -> str | None:
    """sha256 of a plain-text description; None without one (such jobs are never merged as duplicates)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None


def mark_first_crawl(session: Session, source_id: int, run_id: int) -> None:
    """Record the run that first stored this source's listing (kept once set; see pipeline/signals)."""
    session.execute(
        update(Source)
        .where(Source.id == source_id, Source.first_crawl_run_id.is_(None))
        .values(first_crawl_run_id=run_id)
    )


def save_visa_labels(session: Session, labels: Mapping[int, str]) -> int:
    """Store visa_label for these job ids (recomputed from a full posting the listing lacked)."""
    if not labels:
        return 0
    table = Job.metadata.tables["job"]
    stmt = update(table).where(table.c.id == bindparam("job_id")).values(visa_label=bindparam("label"))
    session.execute(stmt, [{"job_id": job_id, "label": label} for job_id, label in labels.items()])
    return len(labels)


def save_descriptions(session: Session, texts: Mapping[int, str]) -> int:
    """Store description_text (and its hash) for these job ids (filter survivors only)."""
    if not texts:
        return 0
    table = Job.metadata.tables["job"]  # Core table: executemany UPDATE with bound parameters
    stmt = (
        update(table)
        .where(table.c.id == bindparam("job_id"))
        .values(description_text=bindparam("text"), description_hash=bindparam("digest"))
    )
    rows = [
        {"job_id": job_id, "text": text, "digest": description_hash(text)} for job_id, text in texts.items()
    ]
    session.execute(stmt, rows)
    return len(rows)


# The profile hash of a job held back when no profile could be built (pipeline/rank.hold_unranked)
NO_PROFILE_HASH = "none"


def ranked_job_ids(
    session: Session, job_ids: Iterable[int], effective_profile_hash: str | None, *, exclude_model: str
) -> set[int]:
    """Jobs already ranked for this effective profile (None: for any), by any model except `exclude_model`
    (the rule fallback, which the LLM should replace on a later run)."""
    ids = list(set(job_ids))
    ranked: set[int] = set()
    for start in range(0, len(ids), _BATCH):
        ranked.update(
            session.scalars(
                select(Ranking.job_id).where(
                    Ranking.job_id.in_(ids[start : start + _BATCH]),
                    Ranking.model != exclude_model,
                    *(
                        [Ranking.effective_profile_hash == effective_profile_hash]
                        if effective_profile_hash is not None
                        else []
                    ),
                )
            )
        )
    return ranked


def upsert_rankings(session: Session, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert rankings; an existing (job, effective profile) row is replaced (e.g. rule -> LLM).

    Each row: job_id, profile_version, effective_profile_hash, model, score, fit, reason.
    """
    for start in range(0, len(rows), _BATCH):
        stmt = pg_insert(Ranking).values([dict(r) for r in rows[start : start + _BATCH]])
        stmt = stmt.on_conflict_do_update(
            index_elements=[Ranking.job_id, Ranking.effective_profile_hash],
            set_={
                "profile_version": stmt.excluded.profile_version,
                "model": stmt.excluded.model,
                "score": stmt.excluded.score,
                "fit": stmt.excluded.fit,
                "reason": stmt.excluded.reason,
                "ranked_at": func.now(),
            },
        )
        session.execute(stmt)
    return len(rows)


def set_run_cost(session: Session, run_id: int, cost_usd: Decimal) -> None:
    if _rowcount(session, update(Run).where(Run.id == run_id).values(cost_usd=cost_usd)) != 1:
        raise LookupError(f"run {run_id} not found")


# --- digest delivery (see digest/send.py) ---------------------------------------------------------

DIGEST_SENDING = "sending"
DIGEST_SENT = "sent"
DIGEST_FAILED = "failed"


def begin_digest(session: Session, run_id: int, job_ids: Iterable[int], rfc_message_id: str) -> None:
    """Record what this run is about to email, BEFORE sending (status "sending")."""
    values = {
        "emailed_job_ids": sorted(set(job_ids)),
        "digest_status": DIGEST_SENDING,
        "digest_rfc_message_id": rfc_message_id,
        "digest_attempted_at": func.now(),
    }
    if _rowcount(session, update(Run).where(Run.id == run_id).values(**values)) != 1:
        raise LookupError(f"run {run_id} not found")


def mark_digest_sent(session: Session, run_id: int, gmail_id: str) -> None:
    session.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(digest_status=DIGEST_SENT, digest_gmail_id=gmail_id, digest_sent_at=func.now())
    )


def mark_digest_failed(session: Session, run_id: int) -> None:
    session.execute(update(Run).where(Run.id == run_id).values(digest_status=DIGEST_FAILED))


def sending_runs(session: Session) -> list[Run]:
    """Runs whose send outcome is unknown (the process stopped mid-send): reconcile with Gmail."""
    return list(session.scalars(select(Run).where(Run.digest_status == DIGEST_SENDING).order_by(Run.id)))


def held_job_ids(session: Session) -> frozenset[int]:
    """Job ids never to put in a new digest: those sent, and those whose send is still unknown
    ("sending", until reconcile settles it). Only a "failed" run's jobs go out again.
    A YC job and the board job it was ever merged into (pipeline/dedupe; the link is kept even when
    the YC row is active again because the board job went) are one role: either sent holds both."""
    statuses = (DIGEST_SENT, DIGEST_SENDING)
    ids = session.scalars(
        select(func.unnest(Run.emailed_job_ids)).where(Run.digest_status.in_(statuses)).distinct()
    )
    held = frozenset(int(i) for i in ids)
    if not held:
        return held
    boards = session.scalars(
        select(Job.merged_into_id).where(Job.id.in_(held), Job.merged_into_id.is_not(None)).distinct()
    )
    yc_rows = session.scalars(select(Job.id).where(Job.merged_into_id.in_(held)))
    return held | frozenset(i for i in boards if i is not None) | frozenset(yc_rows)


@dataclass(frozen=True)
class VisaFields:
    """What a stored job's visa label is computed from (pipeline/visa.stored_label)."""

    job_id: int
    country: str | None
    location_raw: str
    description: str | None
    visa_text: str | None
    visa_label: str | None


def jobs_with_visa_text(session: Session) -> list[VisaFields]:
    """Active jobs whose listing has its own visa field (YC), by id."""
    stmt = (
        select(Job.id, Job.country, Job.location_raw, Job.description_text, Job.visa_text, Job.visa_label)
        .where(Job.status == ACTIVE, Job.visa_text.is_not(None))
        .order_by(Job.id)
    )
    return [
        VisaFields(r.id, r.country, r.location_raw, r.description_text, r.visa_text, r.visa_label)
        for r in session.execute(stmt)
    ]
