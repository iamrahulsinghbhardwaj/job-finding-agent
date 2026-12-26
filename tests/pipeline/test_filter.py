from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import HttpUrl

from jobagent.core.models import Company, JobDetail, NormalizedJob, Platform, RawJob, SourceConfig, Tier
from jobagent.core.registry import load_search_specs
from jobagent.pipeline import filter_config as cfg
from jobagent.pipeline.filter import (
    filter_jobs,
    passes,
    startup_job_passes,
    title_rejection,
    with_details,
    words,
)
from jobagent.pipeline.normalize import normalize

T1, START, OTHER = Tier.T1, Tier.T1_STARTUP, Tier.OTHER


def company(tier: Tier, slug: str = "acme") -> Company:
    return Company(
        slug=slug,
        name=slug.title(),
        tier=tier,
        india_presence=True,
        europe_presence=True,
        us_transfer_path=False,
        sources=[SourceConfig(platform=Platform.GREENHOUSE, tenant=slug)],
    )


def job(
    title: str,
    location: str = "Bengaluru, India",
    min_yoe: int | None = None,
    slug: str = "acme",
    max_yoe: int | None = None,
) -> NormalizedJob:
    """Through the real normalizer, so canonical titles and countries are what production sees."""
    raw = RawJob(
        source_job_id=f"{title}|{location}",
        company_slug=slug,
        title=title,
        location_raw=location,
        url=HttpUrl("https://example.com/job"),
        posted_at=datetime(2026, 11, 20, tzinfo=UTC),
        raw={},
        has_description=True,
        min_yoe=min_yoe,
        max_yoe=max_yoe,
    )
    return normalize(raw, source="greenhouse:acme")


# --- titles (location and experience held fine: Bengaluru, unknown YOE, Tier 1) -----------------

TITLES: list[tuple[str, bool, str]] = [
    # the two from the brief
    ("Senior Engineering Manager", False, "excluded:manager"),
    ("Software Engineer II - Backend", True, "ok"),
    # whole-word exclusions
    ("Internal Tools Engineer", False, "title"),  # "intern" must not hit "Internal": no keyword though
    ("Senior Internal Tools Engineer", True, "ok"),
    ("Software Engineering Intern", False, "excluded:intern"),
    ("Software Engineer Internship, Summer 2027", False, "excluded:internship"),
    ("Staffing Platform Engineer", True, "ok"),
    ("Staff Engineer", False, "excluded:staff"),
    ("Staff Software Engineer, Platform", False, "excluded:staff"),
    ("Principal Engineer, Distributed Systems", False, "excluded:principal"),
    ("Director, Platform Engineering", False, "excluded:director"),
    ("VP of Engineering", False, "excluded:vp"),
    ("Vice President, Backend Engineering", False, "excluded:vice president"),
    ("Head of Platform Engineering", False, "excluded:head of"),
    ("Backend Engineer (Contract)", False, "excluded:contract"),
    ("Senior Backend Engineer - Contractor", False, "excluded:contractor"),
    ("Backend Engineer, Contract-to-hire", False, "excluded:contract"),
    ("Senior Smart Contract Engineer", True, "ok"),  # "contract" only as employment type
    ("Smart Contracts Platform Engineer", True, "ok"),
    ("Senior Manager, Software Development", False, "excluded:manager"),
    # Member of Technical Staff: "staff" there is not an exclusion, and it is an engineering title
    ("Member of Technical Staff, Backend", True, "ok"),
    ("Senior Member of Technical Staff", True, "ok"),
    ("Member of Technical Staff", False, "title_yoe_unknown"),  # plain title: needs stated years
    # engineering word required
    ("Senior Accountant", False, "not_engineering"),
    ("Senior Product Designer, Platform", False, "not_engineering"),
    ("Platform Product Lead", False, "not_engineering"),
    ("Senior Backend Developer", True, "ok"),
    # keywords, on the canonical title
    ("Sr. Software Engineer", True, "ok"),
    ("Snr Software Engineer", True, "ok"),
    ("Back-End Engineer", True, "ok"),
    ("Backend / API Engineer, Radar", True, "ok"),
    ("Software Engineer, Distributed Systems", True, "ok"),
    ("AI Engineer", True, "ok"),
    ("AI/ML Engineer", True, "ok"),
    ("Machine Learning Engineer, Ranking", False, "excluded:machine learning engineer"),
    ("ML Infra Engineer", True, "ok"),
    ("Software Engineer, ML Infrastructure", True, "ok"),
    ("Software Engineer, Frontend", False, "title_yoe_unknown"),
    ("Full-Stack Software Engineer, Communication Tools", False, "title_yoe_unknown"),
    ("Integration Engineer", False, "title"),  # not a plain title either
    ("Data Engineer", False, "title"),
    # SDE2: level 2 only
    ("SDE II", True, "ok"),
    ("SDE 2, Payments", True, "ok"),
    ("Software Development Engineer II", True, "ok"),
    ("SWE-2", True, "ok"),
    ("Software Engineer I", False, "title_yoe_unknown"),  # not SDE2: falls back to the plain rule
    ("SDE III", False, "title_yoe_unknown"),
    ("Software Engineer", False, "title_yoe_unknown"),
    # founding: startups only
    ("Founding Engineer", False, "title"),
    # hardware disciplines: dropped even with a keyword, unless the title also says "software"
    ("Senior Mechanical Design Engineer, Mechanisms", False, "excluded:mechanical"),
    ("Sr. Electrical Harness Engineer", False, "excluded:electrical"),
    ("Sr. Mechatronics Engineer - Actuation & Drivetrain", False, "excluded:mechatronics"),
    ("Senior Optomechanical Engineer", False, "excluded:optomechanical"),
    ("Senior Hardware Engineer", False, "excluded:hardware"),
    ("Senior RF Engineer", False, "excluded:rf"),
    ("Senior Manufacturing Engineer", False, "excluded:manufacturing"),
    ("Senior Civil Engineer", False, "excluded:civil"),
    ("Senior Chemical Engineer", False, "excluded:chemical"),
    ("Senior Firmware Engineer", False, "excluded:firmware"),
    ("Senior Software Engineer, Hardware Health", True, "ok"),
    ("Senior Software Engineer, Manufacturing Infrastructure", True, "ok"),
    ("Senior Platform Engineer, Performance", True, "ok"),  # "rf" only as a whole word
]


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Optomechanical Engineer", "excluded:optomechanical"),
        ("Mechatronics Engineer", "excluded:mechatronics"),
        ("Firmware Engineer", "excluded:firmware"),
        ("Founding Engineer", None),
        ("Backend Engineer", None),
        ("AI/ML Engineer", None),
        ("Systems Software Engineer, First Party Hardware", None),
    ],
)
def test_title_rejection_hardware(title: str, reason: str | None) -> None:
    assert title_rejection(title) == reason


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        # student placements
        ("Founding Engineer Co-op", "excluded:co op"),
        ("Software Engineer Coop, Fall 2027", "excluded:coop"),
        ("Working Student Backend Engineer", "excluded:working student"),
        ("Werkstudent Software Engineer", "excluded:werkstudent"),
        ("Apprentice Software Engineer", "excluded:apprentice"),
        ("Software Engineer, Industrial Placement", "excluded:industrial placement"),
        ("Senior Backend Engineer, Student Experience", None),
        ("Senior Platform Engineer, Ad Placement", None),
        # another language than English
        ("Forward Deployed Engineer - French Speaking", "excluded:language"),
        ("Founding Engineer (Swedish-speaking)", "excluded:language"),
        ("Backend Engineer, German and English speaker", "excluded:language"),
        ("Backend Engineer, fluent in Dutch", "excluded:language"),
        ("Bilingual Platform Engineer", "excluded:language"),
        ("Backend Engineer (English speaking)", None),
        ("Senior Japanese NLP Engineer", None),  # the subject of the work, not a requirement
        ("Software Engineer, Native Learning Experiences", None),
        ("Senior Backend Engineer, Polish and Performance", None),
        ("Backend Engineer (German required)", "excluded:language"),
        ("Native German Speaker, Backend Engineer", "excluded:language"),
        ("Backend Engineer (Bilingual English/Spanish)", "excluded:language"),
        ("Backend Engineer, Spanish/English Bilingual", "excluded:language"),
        ("Senior Software Engineer, React Native (German market)", None),
        ("Senior Platform Engineer, Cloud Native - Polish team", None),
        ("Senior AI Engineer, Japanese Speaker Recognition", None),
        ("Senior Backend Engineer, Spanish-Speaking Markets", None),
        ("Senior Backend Engineer, Bilingual Learning", None),
        ("Backend Engineer (English or French speaking)", None),
        ("Backend Engineer (French or English speaking)", None),
        # the word is the product, not the job
        ("Backend Engineer, Placement Student", "excluded:placement student"),
        ("Senior Backend Engineer, Apprenticeship Platform", None),
        ("Backend Engineer, Apprenticeship Platform", None),
        ("Senior Gameplay Engineer, Co-op", None),
        ("Senior Engineer, Trainee Experience", None),
    ],
)
def test_title_rejection_placements_and_languages(title: str, reason: str | None) -> None:
    assert title_rejection(title) == reason


ML_TITLES: list[tuple[str, bool, str]] = [
    # Machine Learning Engineer roles are not wanted, at any level
    ("Machine Learning Engineer", False, "excluded:machine learning engineer"),
    ("Senior Machine Learning Engineer", False, "excluded:machine learning engineer"),
    ("Machine Learning Engineer II, Enki", False, "excluded:machine learning engineer"),
    ("ML Engineer", False, "excluded:ml engineer"),
    ("Senior ML Engineer", False, "excluded:ml engineer"),
    ("Sr. ML Engineer", False, "excluded:ml engineer"),
    ("Founding ML Engineer", False, "excluded:ml engineer"),
    # words from another team or product do not save one
    ("Machine Learning Engineer, Growth Platform", False, "excluded:machine learning engineer"),
    ("Machine Learning Engineer, Monetization AI/ML", False, "excluded:machine learning engineer"),
    # scientists stay out, as before
    ("Research Scientist", False, "not_engineering"),
    ("Data Scientist", False, "not_engineering"),
    ("Senior Data Scientist", False, "not_engineering"),
    # AI application work stays in
    ("AI Engineer", True, "ok"),
    ("Senior AI Engineer", True, "ok"),
    ("Applied AI Engineer", True, "ok"),
    ("Software Engineer, Applied AI", True, "ok"),
    ("LLM Engineer", True, "ok"),
    ("LLM/ML Engineer (Inference)", True, "ok"),
    ("Machine Learning Engineer, LLMs", True, "ok"),
    ("GenAI Engineer", True, "ok"),
    ("Gen AI Engineer", True, "ok"),
    ("Generative AI Engineer", True, "ok"),
    ("AI Agent Engineer", True, "ok"),
    ("Software Engineer, AI Agents", True, "ok"),
    ("AI/ML Engineer", True, "ok"),
    ("Senior AI / ML Engineer", True, "ok"),
    ("AI/Machine Learning Engineer", True, "ok"),
    ("ML/AI Engineer", True, "ok"),
    ("AI and ML Engineer", True, "ok"),
    ("AI & ML Engineer", True, "ok"),
    ("AI and Machine Learning Engineer", True, "ok"),
    # ML platform and infrastructure are backend work
    ("ML Platform Engineer", True, "ok"),
    ("Machine Learning Platform Engineer", True, "ok"),
    ("ML Infrastructure Engineer", True, "ok"),
    ("ML Infra Engineer", True, "ok"),
    ("Senior Machine Learning Infrastructure Engineer", True, "ok"),
    ("Machine Learning Engineer, ML Platform", True, "ok"),
    ("ML Engineer, Platform", True, "ok"),
    ("Machine Learning Engineer - Infrastructure", True, "ok"),
    ("ML Engineer, Infra", True, "ok"),
    ("ML Engineer, Training Infrastructure", True, "ok"),
    ("Machine Learning Engineer II, Infrastructure", True, "ok"),
    ("Staff ML Engineer, Infrastructure", False, "excluded:staff"),
    ("Machine Learning Infra Engineer", True, "ok"),
    # the AI words do not lift the other exclusions
    ("Staff Applied AI Engineer", False, "excluded:staff"),
    ("LLM Engineer Intern", False, "excluded:intern"),
]


@pytest.mark.parametrize("tier", [T1, START])
@pytest.mark.parametrize(("title", "ok", "reason"), ML_TITLES)
def test_ml_engineer_titles(title: str, ok: bool, reason: str, tier: Tier) -> None:
    assert passes(job(title), company(tier)) == (ok, reason)


@pytest.mark.parametrize(
    "title", [t for t, _, _ in TITLES + ML_TITLES] + ["Founding Engineer", "Founding Engineer Co-op"]
)
@pytest.mark.parametrize("years", [(None, None), (2, None), (4, None), (5, 9), (8, None)])
def test_a_stored_startup_job_gets_the_same_answer(title: str, years: tuple[int | None, int | None]) -> None:
    for location in ("Bengaluru, India", "Remote", "Austin, TX", ""):
        crawled = job(title, location, min_yoe=years[0], max_yoe=years[1])
        stored = startup_job_passes(title=title, location_raw=location, min_yoe=years[0], max_yoe=years[1])
        assert stored == passes(crawled, company(START))


@pytest.mark.parametrize(("title", "ok", "reason"), TITLES)
def test_title_rules_tier1(title: str, ok: bool, reason: str) -> None:
    assert passes(job(title), company(T1)) == (ok, reason)


@pytest.mark.parametrize(
    ("title", "ok", "reason"),
    [
        ("Founding Engineer", True, "ok"),
        ("Founding Software Engineer", True, "ok"),
        ("Founding Product Designer", False, "not_engineering"),
        ("Founding Engineer (Contract)", False, "excluded:contract"),
        ("Senior Engineering Manager", False, "excluded:manager"),
        ("Software Engineer II - Backend", True, "ok"),
        ("Staff Engineer", False, "excluded:staff"),
    ],
)
def test_title_rules_startups(title: str, ok: bool, reason: str) -> None:
    assert passes(job(title, location="San Francisco, CA"), company(START)) == (ok, reason)


def test_founding_is_startup_only() -> None:
    assert passes(job("Founding Engineer"), company(OTHER)) == (False, "title")


# --- locations ------------------------------------------------------------------------------------

GOOD = "Senior Backend Engineer"

LOCATIONS: list[tuple[Tier, str, bool, str]] = [
    (T1, "Bengaluru, India", True, "ok"),
    (T1, "Remote - India", True, "ok"),
    (T1, "Dublin", True, "ok"),
    (T1, "London or Dublin", True, "ok"),
    (T1, "Munich, Germany", True, "ok"),  # Europe by country, not hub city
    (T1, "Copenhagen", True, "ok"),
    (T1, "Zürich", True, "ok"),
    (T1, "San Francisco, CA", False, "location"),
    (T1, "Dublin, CA", False, "location"),  # the US one
    (T1, "US / Canada", False, "location"),
    (T1, "New York or London", True, "ok"),  # ANY country in scope
    (T1, "Paris, France", False, "location"),
    (T1, "Remote", False, "remote_unspecified"),
    (T1, "Multiple Locations, EMEA", False, "unknown_location"),
    (T1, "", False, "unknown_location"),
    (START, "San Francisco, CA", True, "ok"),
    (START, "Remote", True, "remote_unspecified"),  # kept, labelled "Remote (unspecified)"
    (START, "Multiple Locations, EMEA", True, "ok"),
    (START, "Paris, France", True, "ok"),
    (OTHER, "Hyderabad, Telangana, IND", True, "ok"),
    (OTHER, "Dublin", False, "location"),
    (OTHER, "London or Bengaluru", True, "ok"),
    (OTHER, "Remote", False, "remote_unspecified"),
    (OTHER, "AMER", False, "unknown_location"),
]


@pytest.mark.parametrize(("tier", "location", "ok", "reason"), LOCATIONS)
def test_location_rules(tier: Tier, location: str, ok: bool, reason: str) -> None:
    assert passes(job(GOOD, location=location), company(tier)) == (ok, reason)


def test_location_is_checked_before_title() -> None:
    assert passes(job("Senior Engineering Manager", "Paris, France"), company(T1)) == (False, "location")


def test_filter_countries_match_the_crawl_scope() -> None:
    """The filter and companies.yaml's search block must agree, or we crawl what we then drop."""
    specs = load_search_specs(Path(__file__).resolve().parents[2] / "companies.yaml")
    for tier in (T1, OTHER):
        assert cfg.TIER_COUNTRIES[tier] == frozenset(specs[tier].countries)
    assert cfg.TIER_COUNTRIES[START] is None


# --- experience -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "min_yoe", "ok", "reason"),
    [
        (T1, None, True, "ok"),  # unknown passes
        (T1, 2, False, "yoe_low"),
        (T1, 3, True, "ok"),  # Amazon's SDE II minimum
        (T1, 4, True, "ok"),
        (T1, 6, True, "ok"),
        (T1, 7, False, "yoe_high"),
        (START, None, True, "ok"),  # Brick 25: startups use Tier 1's range; unknown still passes
        (START, 2, False, "yoe_low"),
        (START, 3, True, "ok"),
        (START, 6, True, "ok"),
        (START, 10, False, "yoe_high"),
        (OTHER, 2, True, "ok"),
        (OTHER, 10, True, "ok"),
    ],
)
def test_experience_rules(tier: Tier, min_yoe: int | None, ok: bool, reason: str) -> None:
    assert passes(job(GOOD, min_yoe=min_yoe), company(tier)) == (ok, reason)


@pytest.mark.parametrize(
    ("title", "min_yoe", "max_yoe", "ok", "reason"),
    [
        ("Founding Engineer", 5, None, True, "ok"),  # "5+ years"
        ("Founding Engineer", 7, None, False, "yoe_high"),  # "7+ years"
        ("Founding Engineer", 0, 2, False, "yoe_low"),  # "0-2 years"
        ("Founding Engineer", 2, 4, True, "ok"),  # a range overlapping 3-6
        ("Founding Engineer", None, None, True, "ok"),  # unknown passes a keyword title
        ("Senior Backend Engineer", 7, 10, False, "yoe_high"),
    ],
)
def test_startup_experience_uses_tier1_range_and_overlap(
    title: str, min_yoe: int | None, max_yoe: int | None, ok: bool, reason: str
) -> None:
    posting = job(title, "San Francisco, CA", min_yoe=min_yoe, max_yoe=max_yoe)
    assert passes(posting, company(START)) == (ok, reason)


@pytest.mark.parametrize(
    ("title", "ok", "reason"),
    [
        ("Founding Engineer - Contract", False, "excluded:contract"),
        ("Backend Engineer (Contractor)", False, "excluded:contractor"),
        ("Software Engineer, Contract-to-Hire", False, "excluded:contract"),
        ("Backend Engineer, Smart Contracts", True, "ok"),  # "smart contract" is not employment type
        ("Founding Full-Stack Engineer", True, "ok"),
    ],
)
def test_startup_titles(title: str, ok: bool, reason: str) -> None:
    assert passes(job(title, "Remote"), company(START)) == (
        ok,
        reason if ok is False else "remote_unspecified",
    )


PLAIN = [
    "Software Engineer",
    "Software Engineer, Payments",
    "Software Development Engineer, Alexa for Shopping",
    "Member of Technical Staff",
]


@pytest.mark.parametrize("title", PLAIN)
@pytest.mark.parametrize(
    ("tier", "min_yoe", "ok", "reason"),
    [
        (T1, None, False, "title_yoe_unknown"),  # unknown years: fail
        (T1, 2, False, "yoe_low"),
        (T1, 3, True, "ok"),
        (T1, 6, True, "ok"),
        (T1, 7, False, "yoe_high"),
        (OTHER, None, False, "title_yoe_unknown"),
        (OTHER, 10, True, "ok"),  # no range for Other: any stated value
        (START, None, False, "title_yoe_unknown"),
        (START, 1, False, "yoe_low"),
        (START, 4, True, "ok"),
    ],
)
def test_plain_titles_need_stated_years_in_range(
    title: str, tier: Tier, min_yoe: int | None, ok: bool, reason: str
) -> None:
    location = "San Francisco, CA" if tier is START else "Bengaluru, India"
    assert passes(job(title, location, min_yoe=min_yoe), company(tier)) == (ok, reason)


@pytest.mark.parametrize(
    "title",
    [
        "Senior Software Engineer",
        "SDE II",
        "Software Engineer, Backend",
        "Member of Technical Staff, Backend",
    ],
)
def test_keyword_titles_do_not_need_years(title: str) -> None:
    assert passes(job(title), company(T1)) == (True, "ok")


def test_plain_title_rule_never_rescues_non_plain_titles() -> None:
    assert passes(job("Integration Engineer", min_yoe=4), company(T1)) == (False, "title")


@pytest.mark.parametrize(
    ("low", "high", "ok", "reason"),
    [
        (2, 12, True, "ok"),  # Stripe's "2-12+ years": overlaps 3..6
        (2, 3, True, "ok"),  # touches the floor
        (6, 9, True, "ok"),  # touches the cap
        (1, 2, False, "yoe_low"),
        (7, 10, False, "yoe_high"),
        (2, None, False, "yoe_low"),  # "2+ years" is the point 2, not 2..infinity
    ],
)
def test_ranges_pass_when_they_overlap_the_tier(low: int, high: int | None, ok: bool, reason: str) -> None:
    for title in (GOOD, "Software Engineer, Payments and Risk"):  # keyword and plain titles alike
        assert passes(job(title, min_yoe=low, max_yoe=high), company(T1)) == (ok, reason)


def test_details_bring_the_range_too() -> None:
    detail = JobDetail(source_job_id="x", description_text="...", min_yoe=2, max_yoe=12)
    detailed = with_details(job("Software Engineer", min_yoe=8), detail)
    assert (detailed.min_yoe, detailed.max_yoe) == (2, 12)
    assert passes(detailed, company(T1)) == (True, "ok")


def test_title_is_checked_before_experience() -> None:
    assert passes(job("Staff Engineer", min_yoe=10), company(T1)) == (False, "excluded:staff")


def test_details_reapply_the_yoe_rule() -> None:
    """Listing says nothing (passes); the full posting says 8+ years: dropped before ranking."""
    survivor = job(GOOD)
    assert passes(survivor, company(T1)) == (True, "ok")
    detailed = with_details(survivor, JobDetail(source_job_id="x", description_text="...", min_yoe=8))
    assert detailed.min_yoe == 8
    assert passes(detailed, company(T1)) == (False, "yoe_high")


def test_details_without_years_keep_the_listing_value() -> None:
    survivor = job(GOOD, min_yoe=5)
    assert with_details(survivor, JobDetail(source_job_id="x", description_text="...")) is survivor


# --- report ---------------------------------------------------------------------------------------


def test_filter_jobs_counts_per_company_and_reason() -> None:
    companies = {"big": company(T1, "big"), "tiny": company(START, "tiny")}
    jobs = [
        job("Senior Backend Engineer", slug="big"),
        job("Senior Engineering Manager", slug="big"),
        job("Staff Engineer", slug="big"),
        job("Senior Backend Engineer", "Remote", slug="big"),
        job("Founding Engineer", "Remote", slug="tiny"),
        job("Account Executive", slug="tiny"),
    ]
    kept, report = filter_jobs(jobs, companies)
    assert [j.title for j in kept] == ["Senior Backend Engineer", "Founding Engineer"]
    assert report.before == {"big": 4, "tiny": 2}
    assert report.after == {"big": 1, "tiny": 1}
    assert report.total_before == 6
    assert report.total_after == 2
    assert report.reasons == {
        "excluded:manager": 1,
        "excluded:staff": 1,
        "remote_unspecified": 1,
        "not_engineering": 1,
    }
    assert report.remote_unspecified == 1


def test_words_form() -> None:
    assert words("AI/ML Engineer (Back-End)") == " ai ml engineer back end "


def test_config_phrases_are_in_words_form() -> None:
    """A phrase written "Back-End" or "head  of" could never match: catch typos in the config."""
    phrases = (
        cfg.ENGINEERING_WORDS
        + cfg.TITLE_KEYWORDS
        + cfg.PLAIN_TITLES
        + cfg.STARTUP_TITLE_KEYWORDS
        + cfg.EXCLUDED_WORDS
        + cfg.STUDENT_WORDS
        + cfg.STUDENT_EXEMPT
        + cfg.LANGUAGES
        + cfg.AI_WORDS
        + cfg.ML_ENGINEER_WORDS
        + cfg.ML_ENGINEER_EXEMPT
        + cfg.ML_INFRA_WORDS
        + cfg.EXCLUSION_ALLOWED
    )
    for phrase in phrases:
        assert words(phrase).strip() == phrase, phrase


# --- prefiltered sources (e.g. job-alert emails) -----------------------------------------------


def alert_company() -> Company:
    alerts = SourceConfig(
        platform=Platform.EMAIL_ALERT,
        tenant="alerts@careers.example.com",
        prefiltered=True,
        extra={"job_hosts": ["jobs.example.com"]},
    )
    return company(Tier.T1).model_copy(update={"sources": [company(Tier.T1).sources[0], alerts]})


def alert_job(title: str, location: str = "Hyderabad, India") -> NormalizedJob:
    """As an alert email delivers it: no description, so no years."""
    raw = RawJob(
        source_job_id=f"{title}|{location}",
        company_slug="acme",
        title=title,
        location_raw=location,
        url=HttpUrl("https://jobs.example.com/job/1234567"),
        posted_at=None,
        raw={},
    )
    return normalize(raw, source="email_alert:alerts@careers.example.com")


@pytest.mark.parametrize(
    ("title", "ok", "reason"),
    [
        ("Software Engineer", True, "ok"),  # plain title, no years: would be title_yoe_unknown
        ("Software Engineer II", True, "ok"),
        ("Cloud Infrastructure Engineer", True, "ok"),  # no title keyword: would be "title"
        ("Principal Software Engineer", False, "excluded:principal"),
        ("Software Engineering Intern", False, "excluded:intern"),
        ("Software Engineering Manager", False, "excluded:manager"),
        ("Platform Partner Lead", False, "not_engineering"),  # "Platform" alert noise
        ("Product Marketing Manager, Platform", False, "excluded:manager"),
    ],
)
def test_prefiltered_source_skips_title_and_experience_rules_only(title: str, ok: bool, reason: str) -> None:
    assert passes(alert_job(title), alert_company()) == (ok, reason)


def test_prefiltered_source_still_applies_location() -> None:
    assert passes(alert_job("Software Engineer", "Redmond, Washington, United States"), alert_company()) == (
        False,
        "location",
    )


def test_prefiltered_skips_the_experience_rule() -> None:
    too_senior = alert_job("Software Engineer").model_copy(update={"min_yoe": 12})
    assert passes(too_senior, alert_company()) == (True, "ok")


def test_other_sources_of_the_same_company_keep_every_rule() -> None:
    """The flag belongs to the source, not the company: its Greenhouse jobs are filtered as before."""
    assert passes(job("Software Engineer"), alert_company()) == (False, "title_yoe_unknown")
