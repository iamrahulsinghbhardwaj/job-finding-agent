"""Step 3 of processing (HLD §7): the per-tier rule filter. Pure functions, no I/O.

The rules run in a fixed order and the first one that fails is the reason:

1. location: ANY of the job's countries is in the tier's list (TIER_COUNTRIES). A bare "Remote"
   with no country fails for Tier 1 and Other (reason "remote_unspecified") and passes for Tier 1
   Startups, which have no location filter (reason "remote_unspecified": label it in the digest).
2. excluded words (Staff, Principal, Manager, Director, VP, Head of, Intern, Co-op, Contract, ...) and
   a required language other than English ("French Speaking"); Machine Learning Engineer roles, unless
   they are AI application or ML platform / infrastructure work.
3. an engineering word (engineer, developer, member of technical staff).
4. a title keyword, or SDE2 (canonical "Software Engineer" at a level in SDE2_LEVELS);
   Tier 1 Startups also accept "founding". Failing those, a plain title (PLAIN_TITLES:
   "Software Engineer, Payments", "Member of Technical Staff") passes only with a stated min_yoe,
   which rule 5 then checks against the tier's range.
5. experience: the posting's years within the tier's YOE_RANGE; a range ("2-12+ years") passes if
   it overlaps. Unknown min_yoe passes.

A job from a PREFILTERED source (SourceConfig.prefiltered: e.g. a job alert that already searched
for engineering roles, and whose emails carry no description) skips rules 4 and 5: rules 1-3 still
apply, so location, excluded words and non-engineering titles ("Platform Sales Lead") still drop.

Titles are matched on `title_canonical` (never displayed); the lists live in filter_config.
Reasons are short codes, safe for public logs ("excluded:manager", "yoe_high", ...).
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from jobagent.core.models import Company, JobDetail, NormalizedJob, Tier
from jobagent.pipeline import filter_config as cfg
from jobagent.pipeline.locations import parse_location
from jobagent.pipeline.normalize import clean_title, source_key

OK = "ok"
REMOTE_UNSPECIFIED = "remote_unspecified"
UNKNOWN_LOCATION = "unknown_location"
LOCATION = "location"
NOT_ENGINEERING = "not_engineering"
LANGUAGE_REQUIRED = "excluded:language"  # another language than English
TITLE = "title"
TITLE_YOE_UNKNOWN = "title_yoe_unknown"  # plain title, and no stated years to stand in for a level
YOE_LOW = "yoe_low"
YOE_HIGH = "yoe_high"

_NON_WORD = re.compile(r"[^0-9a-z]+")
_LANGUAGE = "(?:" + "|".join(cfg.LANGUAGES) + ")"
# On words(). "speaking" / "speaker" followed by one of these is the product or market, not the candidate
_SUBJECT = (
    "recognition|verification|identification|diarization|separation|embeddings?|practice|"
    "markets?|users?|customers?|regions?|countries|communities"
)
_ROLE = r"(?:(?:senior|founding|software|backend|frontend|full stack|platform|ai|ml) )*(?:engineer|developer)"
_NEEDS_LANGUAGE = re.compile(
    rf" {_LANGUAGE}(?: (?:and|or|english|{_LANGUAGE}))* (?:speaking|speakers?) (?!(?:{_SUBJECT}) )"
    rf"| (?:fluent|speaks)(?: in)?(?: english)?(?: and)? {_LANGUAGE} "
    rf"| {_LANGUAGE} (?:required|mandatory) "
    rf"| bilingual (?:english )?(?:and )?{_LANGUAGE} "
    rf"| {_LANGUAGE} (?:and )?(?:english )?bilingual "
    rf"| bilingual {_ROLE} "
)
_ENGLISH_IS_ENOUGH = re.compile(rf" english or {_LANGUAGE} | {_LANGUAGE} or english ")


def passes(job: NormalizedJob, company: Company) -> tuple[bool, str]:
    """(passed, reason). A passing job's reason is "ok", or "remote_unspecified" for a startup job."""
    return _check(
        company.tier,
        countries=job.countries,
        remote=job.remote,
        title_canonical=job.title_canonical,
        is_sde2=job.title_level is not None and job.title_level in sde2_levels(company),
        years=(job.min_yoe, job.max_yoe),
        prefiltered=is_prefiltered(job, company),
    )


def startup_job_passes(
    *, title: str, location_raw: str, min_yoe: int | None, max_yoe: int | None
) -> tuple[bool, str]:
    """passes() for a stored Tier 1 Startups job (digest/startups), from its stored columns."""
    canonical = clean_title(title)
    location = parse_location(location_raw)
    return _check(
        Tier.T1_STARTUP,
        countries=location.countries,
        remote=location.remote,
        title_canonical=canonical.canonical,
        is_sde2=canonical.level is not None and canonical.level in cfg.SDE2_LEVELS,
        years=(min_yoe, max_yoe),
        prefiltered=False,  # only sources in companies.yaml can be
    )


def _check(
    tier: Tier,
    *,
    countries: Sequence[str],
    remote: bool,
    title_canonical: str,
    is_sde2: bool,
    years: tuple[int | None, int | None],
    prefiltered: bool,
) -> tuple[bool, str]:
    in_scope, location = _location(countries, remote, tier)
    if not in_scope:
        return False, location

    title = words(title_canonical)
    rejected = title_rejection(title_canonical)
    if rejected is not None:
        return False, rejected
    if prefiltered:
        return True, location
    keywords = cfg.TITLE_KEYWORDS + (cfg.STARTUP_TITLE_KEYWORDS if tier is Tier.T1_STARTUP else ())
    if not is_sde2 and not _ml_infrastructure(title) and not any(_has(title, word) for word in keywords):
        if not any(_has(title, word) for word in cfg.PLAIN_TITLES):
            return False, TITLE
        if years[0] is None:
            return False, TITLE_YOE_UNKNOWN

    experience = _experience(*years, tier)
    if experience != OK:
        return False, experience
    return True, location


def title_rejection(title: str) -> str | None:
    """Why a title is not an engineering role: "excluded:<word>", LANGUAGE_REQUIRED or
    NOT_ENGINEERING; None if it is one.
    Title only (no location, level or years): pipeline/signals uses it for "an engineering role"."""
    title_words = words(title)
    allowed = title_words
    for phrase in cfg.EXCLUSION_ALLOWED:
        allowed = allowed.replace(f" {phrase} ", " ")
    for word in cfg.EXCLUDED_WORDS:
        if _has(allowed, word):
            return f"excluded:{word}"
    if not any(_has(title_words, word) for word in cfg.STUDENT_EXEMPT):
        for word in cfg.STUDENT_WORDS:
            if _has(allowed, word):
                return f"excluded:{word}"
    ml_word = ml_engineer_word(title_words)
    if ml_word is not None and not _ml_infrastructure(title_words):
        return f"excluded:{ml_word}"
    if needs_language(title_words):
        return LANGUAGE_REQUIRED
    if not any(_has(title_words, word) for word in cfg.HARDWARE_EXEMPT):
        for word in cfg.HARDWARE_WORDS:
            if _has(title_words, word):
                return f"excluded:{word}"
    if not any(_has(title_words, word) for word in cfg.ENGINEERING_WORDS):
        return NOT_ENGINEERING
    return None


def ml_engineer_word(title_words: str) -> str | None:
    """The phrase that makes a title (in words() form) a Machine Learning Engineer role; None if it is
    not one, or names AI application or ML platform work too."""
    if any(_has(title_words, word) for word in cfg.ML_ENGINEER_EXEMPT):
        return None
    return next((word for word in cfg.ML_ENGINEER_WORDS if _has(title_words, word)), None)


def is_unwanted_ml_role(title: str) -> bool:
    """Engineering, but dropped only for being a Machine Learning Engineer role."""
    word = ml_engineer_word(words(title))
    return word is not None and title_rejection(title) == f"excluded:{word}"


def _ml_infrastructure(title_words: str) -> bool:
    """A Machine Learning Engineer title about infrastructure: backend work, wanted."""
    return any(_has(title_words, word) for word in cfg.ML_ENGINEER_WORDS) and any(
        _has(title_words, word) for word in cfg.ML_INFRA_WORDS
    )


def needs_language(title_words: str) -> bool:
    """The title (in words() form) asks for a language other than English."""
    return bool(_NEEDS_LANGUAGE.search(title_words)) and not _ENGLISH_IS_ENOUGH.search(title_words)


def can_apply(job: NormalizedJob) -> bool:
    """Any of the job's countries is India or a Europe hub (see cfg.CAN_APPLY_COUNTRIES)."""
    return any(country in cfg.CAN_APPLY_COUNTRIES for country in job.countries)


def is_prefiltered(job: NormalizedJob, company: Company) -> bool:
    """The job came from one of the company's sources marked prefiltered in companies.yaml."""
    return any(config.prefiltered and source_key(config) == job.source for config in company.sources)


def sde2_levels(company: Company) -> frozenset[int]:
    """Levels that count as SDE2. Hook for a per-company level map later (Google's SWE III is
    the 4-6 YOE band, Amazon's SDE III is not); today every company uses SDE2_LEVELS."""
    return cfg.SDE2_LEVELS


def with_details(job: NormalizedJob, detail: JobDetail) -> NormalizedJob:
    """The job with min_yoe from its full posting, when the posting states one.

    Re-run passes() on filter survivors after get_details and before ranking: a listing may not
    carry the years, the full posting can.
    """
    if detail.min_yoe is None or (detail.min_yoe, detail.max_yoe) == (job.min_yoe, job.max_yoe):
        return job
    return job.model_copy(update={"min_yoe": detail.min_yoe, "max_yoe": detail.max_yoe})


@dataclass
class FilterReport:
    """Counts only (safe for public logs)."""

    before: Counter[str] = field(default_factory=Counter)  # company slug -> jobs in
    after: Counter[str] = field(default_factory=Counter)  # company slug -> jobs passed
    reasons: Counter[str] = field(default_factory=Counter)  # rejection reason -> jobs
    remote_unspecified: int = 0  # passed startup jobs to label "Remote (unspecified)"

    @property
    def total_before(self) -> int:
        return sum(self.before.values())

    @property
    def total_after(self) -> int:
        return sum(self.after.values())


def filter_jobs(
    jobs: Iterable[NormalizedJob], companies: Mapping[str, Company]
) -> tuple[list[NormalizedJob], FilterReport]:
    """Survivors in input order, plus counts per company and per rejection reason."""
    report = FilterReport()
    kept: list[NormalizedJob] = []
    for job in jobs:
        report.before[job.company_slug] += 1
        ok, reason = passes(job, companies[job.company_slug])
        if not ok:
            report.reasons[reason] += 1
            continue
        report.after[job.company_slug] += 1
        report.remote_unspecified += reason == REMOTE_UNSPECIFIED
        kept.append(job)
    return kept, report


def words(text: str) -> str:
    """Lower-cased, every run of non-letters/digits one space, padded: " senior backend engineer "."""
    return f" {_NON_WORD.sub(' ', text.casefold()).strip()} "


def _has(title_words: str, phrase: str) -> bool:
    return f" {phrase} " in title_words


def _location(countries: Sequence[str], remote: bool, tier: Tier) -> tuple[bool, str]:
    allowed = cfg.TIER_COUNTRIES[tier]
    if not countries:
        # Bare "Remote" (no country): dropped and counted for T1/Other, a labelled pass for startups.
        if remote:
            return allowed is None, REMOTE_UNSPECIFIED
        return (True, OK) if allowed is None else (False, UNKNOWN_LOCATION)
    if allowed is None or any(country in allowed for country in countries):
        return True, OK
    return False, LOCATION


def _experience(min_yoe: int | None, max_yoe: int | None, tier: Tier) -> str:
    bounds = cfg.YOE_RANGE.get(tier)
    if min_yoe is None or bounds is None:
        return OK
    low, high = bounds
    top = max_yoe if max_yoe is not None else min_yoe  # "3+ years" is the point 3, not 3..infinity
    if top < low:
        return YOE_LOW
    if min_yoe > high:
        return YOE_HIGH
    return OK
