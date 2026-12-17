"""Core data models shared by adapters, pipeline and storage.

All models are strict (unknown fields rejected), frozen (immutable once built) and strip
whitespace from strings, so bad registry entries or adapter output fail loudly and early.
"""

from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

NonEmptyStr = Annotated[str, Field(min_length=1)]
# How the board says the role is worked; None: the board does not say.
WorkplaceType = Literal["remote", "hybrid", "onsite"]
PAY_TEXT_MAX = 200
# pipeline/visa.py decides which; display only, never identity, a filter or dedupe
VisaLabel = Literal["Sponsors visa", "No sponsorship", "Remote OK", "India-based", "Unknown"]
VISA_TEXT_MAX = 200
SECONDARY_LOCATIONS_MAX = 1000
SALARY_MAX = 100_000_000  # yearly, in the currency's units


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class Salary(BaseModel):
    """A yearly salary range as the listing states it (YC, Ashby compensation, Lever salaryRange).
    Display only: never identity, a filter or dedupe. min <= max; currency is ISO 4217 (upper case)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min: int = Field(ge=0, le=SALARY_MAX)
    max: int = Field(ge=0, le=SALARY_MAX)
    currency: str = Field(pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.min > self.max:
            raise ValueError("salary min above max")
        return self


class Tier(StrEnum):
    """Brand and pay bar of a company. Set by hand in companies.yaml, never by code."""

    T1 = "T1"
    T1_STARTUP = "T1_STARTUP"
    OTHER = "OTHER"


class Platform(StrEnum):
    """Hiring platform a source is fetched from; one adapter per platform."""

    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    EIGHTFOLD = "eightfold"
    AMAZON = "amazon"
    CUSTOM = "custom"
    EMAIL_ALERT = "email_alert"  # a company's job-alert emails in the bot inbox; tenant = sender address
    YC = "yc"  # a YC company's public jobs page (ycombinator.com/companies/<slug>/jobs); tenant = YC slug


class SourceStatus(StrEnum):
    """Whether the crawler may fetch a source. Set by hand in companies.yaml."""

    ACTIVE = "active"
    BLOCKED = "blocked"  # the site refused automated access; never fetched, no workarounds


class SourceConfig(_Model):
    """Where to fetch one company's jobs: a platform plus its tenant (board token or domain)."""

    platform: Platform
    tenant: NonEmptyStr
    extra: dict[str, Any] = Field(default_factory=dict)
    status: SourceStatus = SourceStatus.ACTIVE
    blocked_reason: str | None = None  # required when blocked: what was seen, and when
    timeout_seconds: float | None = Field(default=None, gt=0, le=3600)  # None: the crawl default
    # The source already searched for engineering roles (e.g. a job alert for "Software Engineer"):
    # the filter skips its title-keyword/level and experience rules, but still applies location,
    # excluded words and the engineering-word rule (see pipeline/filter.py).
    prefiltered: bool = False

    @model_validator(mode="after")
    def _blocked_needs_reason(self) -> Self:
        if self.status is SourceStatus.BLOCKED and not self.blocked_reason:
            raise ValueError("a blocked source needs a blocked_reason")
        if self.status is SourceStatus.ACTIVE and self.blocked_reason:
            raise ValueError("blocked_reason is only allowed when status is blocked")
        return self


class Company(_Model):
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: NonEmptyStr
    tier: Tier
    india_presence: bool
    europe_presence: bool
    us_transfer_path: bool
    # Empty is valid: startups are tracked even with no openings.
    sources: list[SourceConfig] = Field(default_factory=list)

    @property
    def active_sources(self) -> list[SourceConfig]:
        """Sources the crawler may fetch (blocked ones are skipped)."""
        return [s for s in self.sources if s.status is SourceStatus.ACTIVE]


class SearchSpec(_Model):
    keywords: list[str]
    countries: list[str]  # ISO 3166-1 alpha-2, upper case
    max_pages: int = Field(default=5, ge=1, le=50)

    @field_validator("countries", mode="before")
    @classmethod
    def _upper_countries(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [c.strip().upper() if isinstance(c, str) else c for c in value]
        return value

    @field_validator("countries")
    @classmethod
    def _check_iso2(cls, value: list[str]) -> list[str]:
        for code in value:
            if len(code) != 2 or not code.isascii() or not code.isalpha():
                raise ValueError(f"not an ISO-2 country code: {code!r}")
        return value


class RawJob(_Model):
    """A job as listed by a source, before normalization."""

    source_job_id: NonEmptyStr
    company_slug: NonEmptyStr
    title: NonEmptyStr
    location_raw: str
    url: HttpUrl
    posted_at: AwareDatetime | None
    raw: dict[str, Any]
    # From the listing's description. has_description=False means the payload had no description
    # at all, so the years are not known to be absent: the stored values are kept.
    has_description: bool = False
    # The listing's description as plain text ("" when it had none). Kept in memory for the ranker;
    # stored only for filter survivors (job.description_text). Never logged.
    description_text: str = Field(default="", repr=False)
    min_yoe: int | None = Field(default=None, ge=0, le=50)
    max_yoe: int | None = Field(default=None, ge=0, le=50)  # only for an explicit range ("2-12+ years")
    # As the board gives them. Display only: never part of a job's identity, its country or any filter.
    workplace_type: WorkplaceType | None = None
    pay_text: str | None = Field(
        default=None, max_length=PAY_TEXT_MAX
    )  # e.g. "$150K - $275K • Offers Equity"
    # Other locations of a multi-location posting, "; "-joined. Kept apart from location_raw on purpose:
    # country, the Tier 1 location filter, dedupe and the digest section come from location_raw only.
    secondary_locations: str = Field(default="", max_length=SECONDARY_LOCATIONS_MAX)
    # The listing's own visa field (YC listings, Brick 27); None for boards, which have none.
    visa_text: str | None = Field(default=None, max_length=VISA_TEXT_MAX)
    salary: Salary | None = None  # structured yearly range (YC, Ashby, Lever); display only


class JobDetail(_Model):
    source_job_id: NonEmptyStr
    description_text: str = Field(repr=False)
    min_yoe: int | None = Field(default=None, ge=0, le=50)
    max_yoe: int | None = Field(default=None, ge=0, le=50)


class HealthReport(_Model):
    ok: bool
    job_count: int = Field(ge=0)
    schema_hash: str
    error: str | None = None

    @model_validator(mode="after")
    def _error_means_not_ok(self) -> Self:
        if self.error is not None and self.ok:
            raise ValueError("a report with an error cannot be ok")
        return self


class NormalizedJob(_Model):
    """A listing mapped to one schema: canonical title, ISO-2 country, hub city, remote flag.

    `country` is set only when exactly one country was found; `countries` holds all of them
    (so "London / Dublin" keeps both). Unknown or ambiguous locations are None, never guessed.

    `title` is what people see (digest, emails). `title_canonical` is for matching only (filters,
    cross-source dedupe) and must never be displayed.
    """

    source: NonEmptyStr  # which listing it came from, e.g. "amazon:amazon.jobs"
    source_job_id: NonEmptyStr
    company_slug: NonEmptyStr
    title: NonEmptyStr  # original, whitespace cleaned: the one to display
    title_canonical: NonEmptyStr  # matching only, e.g. "Software Engineer II"; never displayed
    title_level: int | None = Field(default=None, ge=1, le=10)
    location_raw: str
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    countries: tuple[str, ...] = ()
    city: str | None = None  # canonical name; see pipeline.locations.HUB_CITIES for the hubs
    remote: bool = False
    url: HttpUrl
    posted_at: AwareDatetime | None
    has_description: bool = False  # see RawJob
    description_text: str = Field(default="", repr=False)  # see RawJob; never logged
    min_yoe: int | None = Field(default=None, ge=0, le=50)  # None = unknown (the YOE rule passes it)
    max_yoe: int | None = Field(default=None, ge=0, le=50)  # only for an explicit range
    workplace_type: WorkplaceType | None = None  # see RawJob; display only
    pay_text: str | None = Field(default=None, max_length=PAY_TEXT_MAX)  # see RawJob; display only
    secondary_locations: str = Field(default="", max_length=SECONDARY_LOCATIONS_MAX)  # see RawJob
    visa_text: str | None = Field(default=None, max_length=VISA_TEXT_MAX)  # see RawJob
    salary: Salary | None = None  # see RawJob; display only
    visa_label: VisaLabel = "Unknown"  # pipeline/visa.py; display only


class NewestBatchRules(_Model):
    """Rules for the newest YC batches: freshly funded, tracked with or without openings."""

    any_size: bool = True
    hiring_required: bool = False


class YcDirectoryConfig(_Model):
    """companies.yaml `directories.yc`: which YC companies become Tier 1 Startups (HLD §4).

    The `newest_batches` most recent batches that have started, plus any upcoming batch, use
    `newest_rules` (active; by default any size, hiring optional). Older batches within
    `batch_years` use the strict rules: active, hiring, and a team size within `team_size`.
    """

    cadence_hours: int = Field(default=24, ge=1, le=336)
    batch_years: int = Field(default=4, ge=1, le=20)
    team_size: tuple[int, int] = (10, 500)
    newest_batches: int = Field(default=2, ge=0, le=8)
    newest_rules: NewestBatchRules = Field(default_factory=NewestBatchRules)

    @model_validator(mode="after")
    def _team_size_is_a_range(self) -> Self:
        low, high = self.team_size
        if not 0 <= low <= high:
            raise ValueError("team_size must be [low, high] with 0 <= low <= high")
        return self


class BoardDetectConfig(_Model):
    """companies.yaml `board_detect`: finding Greenhouse/Lever/Ashby boards for startups (HLD §5)."""

    per_day: int = Field(default=50, ge=0, le=500)  # companies checked per UTC day, at most
    retry_days: int = Field(default=30, ge=1, le=365)  # look again after not_found / mismatch
