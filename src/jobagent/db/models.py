"""SQLAlchemy 2.0 models for HLD section 9 (Phase 1 tables; Signal and Outreach come in Phase 2).

Enum-like columns are plain strings; values are validated by the Pydantic models before they
reach the database. Timestamps are timezone-aware.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names, so migrations and ON CONFLICT can refer to them.
NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

Json = dict[str, Any]
_EMPTY_JSON = text("'{}'::jsonb")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)
    type_annotation_map = {Json: JSONB, datetime: DateTime(timezone=True)}  # noqa: RUF012 (SQLAlchemy setting)


class Company(Base):
    """review_status: "confirmed" (in companies.yaml, or found in the YC directory) or "unreviewed"
    (found elsewhere; tier is only a suggestion until I confirm it). Unreviewed companies appear
    only in the digest's Unreviewed section, never among jobs or suggestions."""

    __tablename__ = "company"
    __table_args__ = (CheckConstraint("review_status IN ('unreviewed', 'confirmed')", name="review_status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    tier: Mapped[str] = mapped_column(String(20))  # T1 / T1_STARTUP / OTHER, set by hand
    source_list: Mapped[str | None] = mapped_column(String(50))  # registry / yc / vc:<fund>
    india_presence: Mapped[bool] = mapped_column(server_default=text("false"))
    europe_presence: Mapped[bool] = mapped_column(server_default=text("false"))
    us_transfer_path: Mapped[bool] = mapped_column(server_default=text("false"))
    yc_batch: Mapped[str | None] = mapped_column(String(10))
    last_round_date: Mapped[date | None] = mapped_column(Date)
    team_size: Mapped[int | None]
    review_status: Mapped[str] = mapped_column(String(20), server_default=text("'confirmed'"))
    website: Mapped[str | None] = mapped_column(Text)
    one_liner: Mapped[str | None] = mapped_column(Text)
    hq_location: Mapped[str | None] = mapped_column(String(200))
    niche: Mapped[str | None] = mapped_column(String(100))  # short label, e.g. "payments infra"
    # YC directory region labels ("India", "Remote", ...): orders board detection (pipeline/board_detect)
    regions: Mapped[list[str]] = mapped_column(ARRAY(String(60)), server_default=text("'{}'"))
    # YC directory hiring flag (None: unknown). is_hiring is refreshed only for companies the YC run
    # returns; it can stay True after a company stops hiring. Use it only for ordering (board checks, YC
    # job pages, new-batch companies in Hot signals), never for ranking jobs (HLD §9). Actual openings
    # come from crawled boards.
    is_hiring: Mapped[bool | None]


class Source(Base):
    __tablename__ = "source"
    __table_args__ = (UniqueConstraint("company_id", "platform", "tenant"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20))  # platform / custom / email_alert / yc
    platform: Mapped[str] = mapped_column(String(30))
    tenant: Mapped[str] = mapped_column(String(200))
    tenant_config: Mapped[Json] = mapped_column(server_default=_EMPTY_JSON)
    # active / blocked / stale (a startup board gone 3 runs in a row: back to board detection)
    status: Mapped[str] = mapped_column(String(20), server_default=text("'active'"))
    blocked_reason: Mapped[str | None] = mapped_column(Text)
    health_status: Mapped[str | None] = mapped_column(String(20))
    last_ok_at: Mapped[datetime | None]
    expected_job_count: Mapped[int | None]
    raw_sample: Mapped[Json | None]  # one recent listing, for debugging schema changes
    # per-query state of paged sources, e.g. {"backfilled": ["|IND|software-development"]}
    crawl_state: Mapped[Json] = mapped_column(server_default=_EMPTY_JSON)
    # Startup boards (pipeline/startup_boards): rotation, and consecutive gone/other-company runs
    last_crawled_at: Mapped[datetime | None]
    failed_runs: Mapped[int] = mapped_column(server_default=text("0"))
    # The run that first stored this source's listing (pipeline/signals: a job from that run was
    # already open when we found the board, so it is not a new role)
    first_crawl_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))


class Run(Base):
    __tablename__ = "run"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    per_source_counts: Mapped[Json] = mapped_column(server_default=_EMPTY_JSON)
    emailed_job_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), server_default=text("'{}'"))
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    # Digest delivery (digest/send.py): None (no digest) -> sending -> sent | failed. emailed_job_ids is
    # recorded BEFORE sending; only runs with status "sent" count as emailed.
    digest_status: Mapped[str | None] = mapped_column(String(10))
    digest_rfc_message_id: Mapped[str | None] = mapped_column(String(200))  # our Message-ID header
    digest_gmail_id: Mapped[str | None] = mapped_column(String(100))  # Gmail's id once sent
    digest_attempted_at: Mapped[datetime | None]
    digest_sent_at: Mapped[datetime | None]


class Job(Base):
    __tablename__ = "job"
    __table_args__ = (
        UniqueConstraint("company_id", "source_job_id"),
        Index("ix_job_source_id_status", "source_id", "status"),
        Index("ix_job_merged_into_id", "merged_into_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    source_job_id: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(Text)
    location_raw: Mapped[str] = mapped_column(Text, server_default=text("''"))
    country: Mapped[str | None] = mapped_column(String(2))  # ISO-2, filled by normalize
    city: Mapped[str | None] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(Text)
    posted_at: Mapped[datetime | None]
    min_yoe: Mapped[int | None]
    max_yoe: Mapped[int | None]  # only for an explicit range ("2-12+ years")
    visa_label: Mapped[str | None] = mapped_column(String(50))
    visa_text: Mapped[str | None] = mapped_column(String(200))  # the listing's own visa field (YC)
    # Yearly range as the listing states it (YC, Ashby, Lever); display only; all three or none
    salary_min: Mapped[int | None]
    salary_max: Mapped[int | None]
    salary_currency: Mapped[str | None] = mapped_column(String(3))
    # A YC job duplicating a board job (pipeline/dedupe.merge_yc_duplicates): the board job is kept
    merged_into_id: Mapped[int | None] = mapped_column(ForeignKey("job.id", ondelete="SET NULL"))
    # As the board gives them; display only (identity, country, filters and dedupe use location_raw)
    workplace_type: Mapped[str | None] = mapped_column(String(10))  # remote / hybrid / onsite
    pay_text: Mapped[str | None] = mapped_column(String(200))
    secondary_locations: Mapped[str | None] = mapped_column(Text)
    description_hash: Mapped[str | None] = mapped_column(String(64))
    # Plain-text description, stored for filter survivors only (ranking, evals re-ranking). Never logged.
    description_text: Mapped[str | None] = mapped_column(Text)
    first_seen: Mapped[datetime] = mapped_column(server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(server_default=func.now())
    first_seen_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))
    last_seen_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))
    missed_runs: Mapped[int] = mapped_column(server_default=text("0"))
    status: Mapped[str] = mapped_column(String(20), server_default=text("'active'"))  # active / stale


class Ranking(Base):
    __tablename__ = "ranking"
    # One ranking per job per effective profile (profile version + overrides): new overrides re-rank.
    __table_args__ = (UniqueConstraint("job_id", "effective_profile_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"))
    profile_version: Mapped[int]
    # sha256(profile_version + overrides content): exactly which profile the job was ranked against
    effective_profile_hash: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(100))
    score: Mapped[int]
    fit: Mapped[str] = mapped_column(String(10))  # High / Medium / Low
    reason: Mapped[str] = mapped_column(Text)
    ranked_at: Mapped[datetime] = mapped_column(server_default=func.now())


class DeadLetter(Base):
    __tablename__ = "dead_letter"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"))
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    error: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class CvProfile(Base):
    """One row per CV version (HLD §10). id is the profile version a Ranking row records.

    hash is the profile key: sha256 of CV text + model + prompt version (pipeline/profile.py).
    Indexed, not unique: going back to an older CV simply becomes the newest version.
    profile_json is derived from the private CV: never log it.
    """

    __tablename__ = "cv_profile"
    __table_args__ = (Index("ix_cv_profile_hash", "hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    hash: Mapped[str] = mapped_column(String(64))  # profile key, see the docstring
    model: Mapped[str] = mapped_column(String(100))
    profile_json: Mapped[Json]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class EvalLabel(Base):
    """One hand label per job for the ranking evals (evals/label.py): 2 = would apply, 1 = maybe,
    0 = no. Keyed by company slug + the source's own job id, which survive a rebuilt database
    (job.id would not). Labelling the same job again replaces the label. shown_as records which
    pool the card came from: a ranked filter survivor, or a filter-rejected job (the filter check).
    """

    __tablename__ = "eval_label"
    __table_args__ = (
        UniqueConstraint("company_slug", "source_job_id"),
        CheckConstraint("label IN (0, 1, 2)", name="label"),
        CheckConstraint("shown_as IN ('ranked', 'rejected')", name="shown_as"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_slug: Mapped[str] = mapped_column(String(100))
    source_job_id: Mapped[str] = mapped_column(String(200))
    label: Mapped[int] = mapped_column(SmallInteger)
    shown_as: Mapped[str] = mapped_column(String(10))
    labelled_at: Mapped[datetime] = mapped_column(server_default=func.now())


class EvalResult(Base):
    """One row per eval run (evals/run_eval.py). kind "eval": the metrics; kind "noise": the
    per-metric difference between two identical runs (the noise floor). Counts and metrics only."""

    __tablename__ = "eval_result"
    __table_args__ = (CheckConstraint("kind IN ('eval', 'noise')", name="kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    kind: Mapped[str] = mapped_column(String(10))
    model: Mapped[str] = mapped_column(String(100))
    prompt_hash: Mapped[str] = mapped_column(String(16))
    effective_profile_hash: Mapped[str] = mapped_column(String(64))
    repeat: Mapped[int]
    labelled: Mapped[int]  # labelled jobs that pass the filter (the ranking set)
    relevant: Mapped[int]  # of those, labelled "would apply"
    metrics: Mapped[Json]  # {"precision@10": 0.7, ...}; a metric with no answer is null
    rejected_labelled: Mapped[int]  # labelled jobs the filter rejects
    rejected_would_apply: Mapped[int]
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))


class Signal(Base):
    """Something that happened at a company (HLD §6): drives Hot signals and suggestions.
    dedupe_key identifies the event per kind (db/signals.dedupe_key), so re-reading a source
    never stores the same signal twice."""

    __tablename__ = "signal"
    __table_args__ = (
        UniqueConstraint("company_id", "kind", "dedupe_key"),
        CheckConstraint(
            "kind IN ('new_batch', 'first_eng_post', 'team_growth', 'new_role', 'funding', 'launch')",
            name="kind",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20))
    occurred_at: Mapped[datetime]
    detail: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class CompanySize(Base):
    """Team size history (pipeline/signals team_growth): a row when a size is first seen and each time it
    changes, so the size "30+ days ago" can be read back."""

    __tablename__ = "company_size"
    __table_args__ = (Index("ix_company_size_company_id_observed_at", "company_id", "observed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    team_size: Mapped[int]
    observed_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Outreach(Base):
    """One cold-outreach thread per company. The system only ever creates drafts; "sent" means I
    sent it myself. At most one open (not closed or expired) row per company, enforced by a partial
    unique index. drafted_at / followed_up_at record when each draft was made (the daily draft cap).
    score_json: a suggestion's score parts, fit, why_you and angle (pipeline/suggest; never logged)."""

    __tablename__ = "outreach"
    __table_args__ = (
        CheckConstraint(
            "status IN ('suggested', 'drafted', 'sent', 'followed_up', 'replied', 'closed', 'expired')",
            name="status",
        ),
        Index(
            "uq_outreach_open_company",
            "company_id",
            unique=True,
            postgresql_where=text("status NOT IN ('closed', 'expired')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20))
    gmail_draft_id: Mapped[str | None] = mapped_column(String(100))
    brief_json: Mapped[Json | None]
    drafted_at: Mapped[datetime | None]
    followed_up_at: Mapped[datetime | None]
    last_action_at: Mapped[datetime]
    cool_off_until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    score_json: Mapped[Json | None]
    # I replied "draft N" and the draft is not made yet. Deferred: a local preview that reads whole rows
    # still works on a database without migration 0017.
    draft_requested_at: Mapped[datetime | None] = mapped_column(deferred=True)


class CompanyFit(Base):
    """The suggester's LLM fit for a company (pipeline/suggest), reused for 30 days unless the
    company gets a new signal (a signal id above signal_watermark), the effective profile changes or
    the prompt changes (prompt_hash). why_you and angle are private text: never logged."""

    __tablename__ = "company_fit"
    __table_args__ = (CheckConstraint("fit BETWEEN 0 AND 100", name="fit"),)

    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), primary_key=True)
    effective_profile_hash: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(100))
    fit: Mapped[int]
    why_you: Mapped[str] = mapped_column(Text)
    angle: Mapped[str] = mapped_column(Text)
    signal_watermark: Mapped[int] = mapped_column(server_default=text("0"))
    scored_at: Mapped[datetime]
    prompt_hash: Mapped[str] = mapped_column(String(16), server_default=text("''"))  # pipeline/suggest


class Command(Base):
    """One reply from my inbox, with all its commands ("draft 3", "skip 4 stack"). gmail_message_id is
    unique, so a reply is applied at most once. raw_text (only the lines I wrote) is my own text: never
    logged. parsed_json: {"results": [...]}, one per command line (pipeline/commands). error: why the
    whole reply was refused. reported_run_id: the run whose digest carried the results."""

    __tablename__ = "command"

    id: Mapped[int] = mapped_column(primary_key=True)
    gmail_message_id: Mapped[str] = mapped_column(String(100), unique=True)
    raw_text: Mapped[str] = mapped_column(Text)
    parsed_json: Mapped[Json | None]
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())
    applied_at: Mapped[datetime | None]
    error: Mapped[str | None] = mapped_column(Text)
    reported_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("run.id", ondelete="SET NULL"), deferred=True
    )


class DigestItem(Base):
    """A numbered line in one run's digest, so "draft 3" in a reply maps back to a job or company.
    ref_id is a job id or a company id depending on kind (no foreign key: lookups check it exists)."""

    __tablename__ = "digest_item"
    __table_args__ = (
        UniqueConstraint("run_id", "number"),
        CheckConstraint("kind IN ('job', 'company')", name="kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"))
    number: Mapped[int]
    kind: Mapped[str] = mapped_column(String(10))
    ref_id: Mapped[int]


class IngestRun(Base):
    """One company-directory ingestion (name "yc"), YC job pages step ("yc_jobs") or whole run
    ("run_time", db/run_times). status: running -> ok | failed | blocked, plus
    "unblocked": a marker row written when I clear a block on purpose (jobs.yc --unblock).
    A "blocked" latest row stops the ingestion until then. counts and error are safe for logs."""

    __tablename__ = "ingest_run"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'ok', 'failed', 'blocked', 'unblocked')", name="status"),
        Index("ix_ingest_run_name_started_at", "name", "started_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(30))
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    status: Mapped[str] = mapped_column(String(10), server_default=text("'running'"))
    counts: Mapped[Json] = mapped_column(server_default=_EMPTY_JSON)
    error: Mapped[str | None] = mapped_column(Text)


class BoardCheck(Base):
    """The last board-detection outcome for one company (pipeline/board_detect). retry_after: when to
    look again; None means never automatically (found, or blocked by the site). error: type and host.
    stale: a found board that failed 3 crawls in a row (pipeline/startup_boards): detected again later."""

    __tablename__ = "board_check"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('found', 'not_found', 'mismatch', 'blocked', 'failed', 'not_started', 'stale')",
            name="outcome",
        ),
        UniqueConstraint("company_id"),
        Index("ix_board_check_checked_at", "checked_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    outcome: Mapped[str] = mapped_column(String(12))
    platform: Mapped[str | None] = mapped_column(String(30))
    tenant: Mapped[str | None] = mapped_column(String(200))
    checked_at: Mapped[datetime] = mapped_column(server_default=func.now())
    retry_after: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(server_default=text("1"))
    error: Mapped[str | None] = mapped_column(Text)
