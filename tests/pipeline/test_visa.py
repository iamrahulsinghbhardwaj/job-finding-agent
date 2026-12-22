"""Visa labels (pipeline/visa.py): real sentences from public postings (tests/fixtures/visa), written
phrases for what no fetched posting said, and the order India -> YC field -> phrases -> remote."""

import pytest

from jobagent.pipeline.locations import parse_location
from jobagent.pipeline.visa import (
    INDIA_BASED,
    LABELS,
    NO_SPONSORSHIP,
    REMOTE_OK,
    SPONSORS,
    UNKNOWN,
    citizens_only,
    from_description,
    from_yc,
    stored_countries,
    stored_label,
    visa_label,
)
from tests.adapters.conftest import load_fixture

POSTINGS = load_fixture("visa/postings.json")["postings"]

# Real sentences (fetched 14 Dec 2026), by a piece of their text -> what the description says.
# Of 541 postings searched (359 stored descriptions, 182 on the 17 startup boards) none offered
# sponsorship: these are what "sponsor" / "visa" / "authorization" / "relocation" really looked like.
REAL: dict[str, str | None] = {
    "US work authorization": NO_SPONSORSHIP,  # a requirement bullet
    "Relocation Assistance: We want the best talent": None,  # relocation alone says nothing
    "Relocation assistance": None,
    "vendors, sponsorships, booth design": None,  # event sponsorship
    "We'd sponsor and co-publish AI security research": None,
    "each account's executive sponsor": None,
    "Flights, hotels, visas, team visits": None,  # travel visas, no sponsor word
    "Employer sponsored medical": None,
    "company-sponsored affinity groups": None,
    "executive sponsorship": None,
    "VP-sponsored charter": None,
}


def test_every_fixture_sentence_has_an_expectation() -> None:
    assert len(POSTINGS) == len(REAL)
    for posting in POSTINGS:
        assert posting["source_url"].startswith("https://")
        assert "?" not in posting["source_url"]
        assert sum(piece in posting["excerpt"] for piece in REAL) >= 1, posting["excerpt"]


@pytest.mark.parametrize("piece", list(REAL))
def test_real_sentences(piece: str) -> None:
    posting = next(p for p in POSTINGS if piece in p["excerpt"])
    assert from_description(posting["excerpt"]) == REAL[piece]


@pytest.mark.parametrize("posting", POSTINGS, ids=lambda p: p["excerpt"][:40])
def test_real_postings_full_label(posting: dict[str, str]) -> None:
    """With their real locations: India first; a US or UK location alone stays Unknown."""
    location = parse_location(posting["location"])
    label = visa_label(
        countries=location.countries,
        remote=location.remote,
        location_raw=posting["location"],
        description=posting["excerpt"],
    )
    if "IN" in location.countries:
        assert label == INDIA_BASED
    else:
        assert label == (REAL[next(p for p in REAL if p in posting["excerpt"])] or UNKNOWN)


# Written phrases (no fetched posting had them), the forms the rules are for.
WRITTEN: list[tuple[str, str | None]] = [
    ("Visa sponsorship available.", SPONSORS),
    ("We offer visa sponsorship and relocation support.", SPONSORS),
    ("We will sponsor your H-1B transfer.", SPONSORS),
    ("Sponsorship is available for the right candidate, including work permits.", SPONSORS),
    ("We support immigration and will sponsor where needed.", SPONSORS),
    ("We will not sponsor visas for this role.", NO_SPONSORSHIP),
    ("Visa sponsorship is not available.", NO_SPONSORSHIP),
    ("We are unable to sponsor employment visas.", NO_SPONSORSHIP),
    ("No sponsorship.", NO_SPONSORSHIP),
    ("This role is not eligible for visa sponsorship.", NO_SPONSORSHIP),
    ("Candidates must be authorized to work in the United States.", NO_SPONSORSHIP),
    ("You must have the right to work in the UK.", NO_SPONSORSHIP),
    ("We sponsor conferences like KubeCon and PyCon every year.", None),  # no visa word nearby
    ("Relocation support available.", None),
    ("Relocation assistance and a generous stipend.", None),
    # "sponsor" too far from "visa": more than 8 words apart
    ("We sponsor many open source projects, meetups and community events and we also handle visa", None),
    ("We sponsor visas. We do not sponsor H-1B transfers.", UNKNOWN),  # both said: never a guess
    ("", None),
]


@pytest.mark.parametrize(("text", "expected"), WRITTEN)
def test_written_phrases(text: str, expected: str | None) -> None:
    assert from_description(text) == expected


def test_bullet_lines_are_separate_sentences() -> None:
    text = "What we offer:\n- Visa sponsorship\n- Relocation assistance\nAbout you:\n- Sponsor of good tests"
    assert from_description(text) == SPONSORS


# --- the order ------------------------------------------------------------------------------------


def label(location: str, description: str = "", yc_visa: str | None = None) -> str:
    parsed = parse_location(location)
    return visa_label(
        countries=parsed.countries,
        remote=parsed.remote,
        location_raw=location,
        description=description,
        yc_visa=yc_visa,
    )


def test_india_first_even_with_an_authorization_requirement() -> None:
    assert label("Bengaluru, India", "Candidates must be authorized to work in India.") == INDIA_BASED
    assert label("Remote - India") == INDIA_BASED
    assert label("Bengaluru, India", yc_visa="US citizen/visa only") == INDIA_BASED


def test_yc_field_before_phrases() -> None:
    no_visa = "We will not sponsor visas."
    assert label("San Francisco, CA", no_visa, yc_visa="Will sponsor") == SPONSORS
    assert (
        label("San Francisco, CA", "Visa sponsorship available.", yc_visa="US citizen only") == NO_SPONSORSHIP
    )
    assert label("San Francisco, CA", no_visa, yc_visa="") == NO_SPONSORSHIP  # empty field: phrases


def test_phrases_before_remote() -> None:
    assert label("Remote - Worldwide", "We will not sponsor visas.") == NO_SPONSORSHIP
    assert label("Remote - Worldwide") == REMOTE_OK
    assert label("Remote (Anywhere)") == REMOTE_OK


@pytest.mark.parametrize(
    "location", ["Remote", "Remote - US", "San Francisco, CA", "London, UK", "Singapore", "New York City"]
)
def test_location_alone_says_nothing_about_sponsorship(location: str) -> None:
    assert label(location) == UNKNOWN


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Will sponsor", SPONSORS),
        ("We sponsor visas", SPONSORS),
        ("US citizen/visa only", NO_SPONSORSHIP),
        ("Only US citizens", NO_SPONSORSHIP),
        ("Will not sponsor", NO_SPONSORSHIP),
        ("", None),
        (None, None),
        ("Remote friendly", None),
    ],
)
def test_yc_field(value: str | None, expected: str | None) -> None:
    assert from_yc(value) == expected


def test_labels() -> None:
    assert LABELS == ("Sponsors visa", "No sponsorship", "Remote OK", "India-based", "Unknown")


# --- "US citizen/visa only" is about the US only (fix-suggest-scoring) ------------------------------


@pytest.mark.parametrize(
    ("countries", "expected"),
    [
        ((), NO_SPONSORSHIP),  # no readable country: still a clear no
        (("US",), NO_SPONSORSHIP),
        (("US", "GB"), NO_SPONSORSHIP),  # a US location among others
        (("GB",), None),  # only outside the US: the US rule says nothing
        (("DE", "SE"), None),
    ],
)
def test_citizens_only_is_a_clear_no_only_for_us_jobs(
    countries: tuple[str, ...], expected: str | None
) -> None:
    assert from_yc("US citizen/visa only", countries) == expected
    assert from_yc("Only US citizens", countries) == expected


def test_citizens_only_on_a_london_job_is_unknown_in_the_label() -> None:
    assert label("London, UK", yc_visa="US citizen/visa only") == UNKNOWN
    assert label("San Francisco, CA", yc_visa="US citizen/visa only") == NO_SPONSORSHIP
    assert label("Remote", yc_visa="US citizen/visa only") == NO_SPONSORSHIP


def test_citizens_only_on_a_london_job_lets_the_description_decide() -> None:
    posting = "We offer full visa sponsorship."
    assert label("London, UK", posting, yc_visa="US citizen/visa only") == SPONSORS
    assert label("San Francisco, CA", posting, yc_visa="US citizen/visa only") == NO_SPONSORSHIP


def test_citizens_only_helper() -> None:
    assert citizens_only("US citizen/visa only")
    assert citizens_only("Only US citizens")
    assert not citizens_only("US citizenship/visa not required")
    assert not citizens_only(None)


def test_a_negation_stays_a_clear_no_anywhere() -> None:
    assert from_yc("Will not sponsor", ("GB",)) == NO_SPONSORSHIP


def test_stored_label_reads_countries_from_the_location_then_the_stored_country() -> None:
    assert stored_countries("GB", "London, UK") == ("GB",)
    assert stored_countries("GB", "somewhere vague") == ("GB",)
    assert stored_countries(None, "somewhere vague") == ()
    london = stored_label(
        country="GB", location_raw="London, UK", description=None, yc_visa="US citizen/visa only"
    )
    assert london == UNKNOWN
