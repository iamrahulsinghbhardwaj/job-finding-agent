# Principle for the filter: drop only when confident.

"""Every list the rule filter uses (HLD §4, §7 step 3). Edit here; pipeline/filter.py holds the logic.

How phrases match: the title (its canonical form, so "Sr." reads "Senior" and "SDE 2" reads
"Software Engineer II") is lower-cased and every run of non-letters/digits becomes one space,
so "Back-End" reads "back end" and "AI/ML Engineer" reads "ai ml engineer". A phrase matches
only as whole words: "intern" does not hit "Internal Tools", "staff" does not hit "Staffing".
Write phrases in that same form: lower case, words separated by single spaces.
"""

from jobagent.core.models import Tier

# --- location (by country, ISO-2; "in scope" = ANY of the job's countries is listed) -----------

EUROPE_HUB_COUNTRIES = frozenset({"IE", "GB", "NL", "DE", "CH", "PL", "SE", "DK"})

# None = no location filter for that tier.
TIER_COUNTRIES: dict[Tier, frozenset[str] | None] = {
    Tier.T1: frozenset({"IN"}) | EUROPE_HUB_COUNTRIES,
    Tier.T1_STARTUP: None,
    Tier.OTHER: frozenset({"IN"}),
}

# Where I can apply without a visa question (startup jobs: rank order now, the digest's "Can apply"
# subsection later): India, the Europe hubs, and remote roles that include India ("Remote - India"
# parses to IN). A bare "Remote" names no country, so it is not counted.
CAN_APPLY_COUNTRIES = frozenset({"IN"}) | EUROPE_HUB_COUNTRIES

REMOTE_UNSPECIFIED_LABEL = "Remote (unspecified)"  # digest label for startup jobs with bare "Remote"

# --- title -------------------------------------------------------------------------------------

# A title must name an engineering role...
ENGINEERING_WORDS: tuple[str, ...] = (
    "engineer",
    "developer",
    "member of technical staff",  # OpenAI's standard title
)

# AI application work: wanted, in any engineering title.
AI_WORDS: tuple[str, ...] = (
    "applied ai",
    "llm",
    "llms",
    "genai",
    "gen ai",
    "generative ai",
    "ai agent",
    "ai agents",
)

# ...and match at least one of these...
TITLE_KEYWORDS: tuple[str, ...] = (
    "senior",
    "backend",
    "back end",
    "platform",
    "distributed systems",
    "ai engineer",
    "ai ml engineer",  # "ML Engineer" alone is dropped, see ML_ENGINEER_WORDS
    "ai machine learning engineer",
    "ai and ml engineer",
    "ai and machine learning engineer",
    *AI_WORDS,
    "ml infra",
    "ml infrastructure",
    "machine learning infra",
    "machine learning infrastructure",
)

# ...or be SDE2: canonical "Software Engineer" at one of these levels ("SDE II", "SWE 2", ...)...
SDE2_LEVELS: frozenset[int] = frozenset({2})

# ...or be a plain engineering title (no level, no keyword: "Software Engineer, Payments") AND
# state min_yoe within the tier's YOE_RANGE (any stated value for tiers without one). The years
# stand in for the missing level, so an unknown min_yoe fails ("title_yoe_unknown").
PLAIN_TITLES: tuple[str, ...] = (
    "software engineer",  # canonical form: also SDE, SWE, Software Development Engineer
    "member of technical staff",
)

# Extra keywords for Tier 1 Startups only.
STARTUP_TITLE_KEYWORDS: tuple[str, ...] = ("founding",)

# A title containing any of these is dropped (all tiers).
EXCLUDED_WORDS: tuple[str, ...] = (
    "staff",
    "principal",
    "manager",
    "director",
    "vp",
    "vice president",
    "head of",
    "intern",
    "internship",
    # employment type only; "smart contract" is allowed below
    "contract",
    "contractor",
    "contract to hire",
)

# Student placements: dropped (all tiers) unless the title also says "senior", where the word is the
# product ("Senior Gameplay Engineer, Co-op"). "student" and "placement" alone are not listed ("Student
# Experience", "Ad Placement").
STUDENT_WORDS: tuple[str, ...] = (
    "co op",
    "coop",
    "working student",
    "werkstudent",
    "student placement",
    "placement student",
    "industrial placement",
    "placement year",
    "year in industry",
    "apprentice",
    "apprenticeship",
    "trainee",
)
STUDENT_EXEMPT: tuple[str, ...] = ("senior",)

# Machine Learning Engineer roles are dropped (all tiers), "Senior" and "Founding" included, unless the
# title also names AI application work or ML platform / infrastructure, which is backend work. "Platform"
# alone does not save one: "Machine Learning Engineer, Growth Platform" is an ML role on a product team.
ML_ENGINEER_WORDS: tuple[str, ...] = ("ml engineer", "machine learning engineer")
ML_ENGINEER_EXEMPT: tuple[str, ...] = (
    "ai engineer",
    "ai ml engineer",
    "ai machine learning engineer",
    "ai and ml engineer",
    "ai and machine learning engineer",
    *AI_WORDS,
    "ml platform",
    "ml engineer platform",
    "machine learning platform",
    "machine learning engineer platform",
)
# These save one wherever they stand, and count as its title keyword: "ML Engineer, Training Infrastructure".
ML_INFRA_WORDS: tuple[str, ...] = ("infra", "infrastructure")

# A title asking for one of these languages is dropped (all tiers; filter.needs_language): "French
# Speaking", "German and English speaker", "fluent in Dutch", "bilingual engineer". Kept: English alone
# or as an alternative ("English or French speaking"), and a language that describes the product, market
# or team ("Japanese Speaker Recognition", "React Native (German market)").
LANGUAGES: tuple[str, ...] = (
    "arabic",
    "cantonese",
    "chinese",
    "czech",
    "danish",
    "dutch",
    "finnish",
    "french",
    "german",
    "greek",
    "hebrew",
    "hungarian",
    "indonesian",
    "italian",
    "japanese",
    "korean",
    "mandarin",
    "norwegian",
    "polish",
    "portuguese",
    "romanian",
    "russian",
    "spanish",
    "swedish",
    "thai",
    "turkish",
    "ukrainian",
    "vietnamese",
)

# Hardware disciplines (Brick 26): a title with one of these is dropped (all tiers) unless it also says
# "software" ("Software Engineer, Hardware Health" and "Software Engineer, Manufacturing Infrastructure"
# stay). Firmware is embedded work, not the backend/ML roles this agent looks for.
HARDWARE_WORDS: tuple[str, ...] = (
    "mechanical",
    "optomechanical",
    "mechatronics",
    "electrical",
    "hardware",
    "rf",
    "manufacturing",
    "civil",
    "chemical",
    "firmware",
)
HARDWARE_EXEMPT: tuple[str, ...] = ("software",)

# Phrases removed from the title BEFORE the exclusion check, so their words never exclude it.
EXCLUSION_ALLOWED: tuple[str, ...] = (
    "member of technical staff",
    "smart contract",
    "smart contracts",
    "apprenticeship platform",
)

# --- experience (min_yoe from the posting; unknown passes, except for PLAIN_TITLES) -----------

# Inclusive (low, high) bounds per tier. Missing tier = no rule. A posting asking "N+ years" is the
# point N; one giving a range "N-M years" (min_yoe..max_yoe) is in scope if it overlaps the bounds.
YOE_RANGE: dict[Tier, tuple[int, int]] = {
    Tier.T1: (3, 6),  # 3, not 4: Amazon's standard SDE II minimum is "3+ years"
    Tier.T1_STARTUP: (3, 6),  # same range and overlap rule (Brick 25): 5+ passes, 7+ and 0-2 fail
}
