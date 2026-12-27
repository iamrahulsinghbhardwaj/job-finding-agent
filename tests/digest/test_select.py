"""build_digest without a database: sections, the High/Medium rule, merging, stars, subject."""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from jobagent.digest.select import (
    EUROPE,
    INDIA,
    LOCATION_UNCLEAR,
    MAX_LINES,
    MEDIUM_FULL,
    STARTUP_CAN,
    STARTUP_LINES,
    STARTUP_OUTREACH,
    DigestRow,
    build_digest,
    days_since,
    yoe_text,
)
from jobagent.pipeline.rank import RULE_MODEL

TODAY = date(2026, 11, 27)


def row(job_id: int, score: int = 80, **changes: object) -> DigestRow:
    base = DigestRow(
        job_id=job_id,
        score=score,
        fit="High" if score >= 75 else "Medium" if score >= 50 else "Low",
        reason=f"Reason {job_id}.",
        model="gpt-5.4-mini",
        title=f"Software Engineer {job_id}",
        company="Acme",
        company_slug="acme",
        us_transfer_path=False,
        country="IN",
        city="Bengaluru",
        location_raw="Bengaluru, India",
        min_yoe=3,
        max_yoe=None,
        posted_at=datetime(2026, 11, 20, tzinfo=UTC),
        url=f"https://example.com/jobs/{job_id}",
        description_hash=f"hash-{job_id}",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def section(digest: object, name: str):
    assert digest is not None
    return next(s for s in digest.sections if s.name == name)  # type: ignore[attr-defined]


# --- the High / Medium rule (same for every section) ------------------------------------------


def test_all_high_full_top_10_medium_full_rest_compact() -> None:
    rows = [row(i, 90) for i in range(1, 4)] + [row(100 + i, 74 - i) for i in range(14)]
    india = section(build_digest(rows, TODAY), INDIA)
    assert [line.fit for line in india.full] == ["High"] * 3 + ["Medium"] * MEDIUM_FULL
    assert [line.score for line in india.full[3:]] == list(range(74, 64, -1))  # best Medium first
    assert [line.score for line in india.compact] == [64, 63, 62, 61]  # nothing held back
    assert india.count == 17


def test_more_than_ten_high_are_all_in_full() -> None:
    india = section(build_digest([row(i, 80 + i % 10) for i in range(25)], TODAY), INDIA)
    assert len(india.full) == 25
    assert india.compact == []


def test_low_is_never_in_the_digest() -> None:
    assert build_digest([row(1, 40)], TODAY) is None


def test_europe_follows_the_same_rule() -> None:
    rows = [row(i, 60, country="IE", city="Dublin") for i in range(13)]
    europe = section(build_digest(rows, TODAY), EUROPE)
    assert (len(europe.full), len(europe.compact)) == (MEDIUM_FULL, 3)


# --- sections ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("country", "location_raw", "expected"),
    [
        ("IN", "Hyderabad, India", INDIA),
        ("GB", "London, UK", EUROPE),
        ("CH", "Zurich", EUROPE),
        (None, "London, UK / Dublin, Ireland", EUROPE),  # multi-country: re-parsed
        (None, "Bengaluru, India; Dublin, Ireland", INDIA),  # India first
        ("US", "Seattle, WA", None),  # neither section
    ],
)
def test_section_by_country(country: str | None, location_raw: str, expected: str | None) -> None:
    digest = build_digest([row(1, country=country, location_raw=location_raw)], TODAY)
    names = [s.name for s in digest.sections] if digest else []
    assert names == ([expected] if expected else [])


def test_star_only_in_europe_for_us_transfer_path_companies() -> None:
    rows = [
        row(1, us_transfer_path=True),
        row(2, us_transfer_path=True, country="IE", city="Dublin"),
        row(3, us_transfer_path=False, country="IE", city="Dublin"),
    ]
    digest = build_digest(rows, TODAY)
    india, europe = section(digest, INDIA), section(digest, EUROPE)
    assert [line.star for line in india.lines] == [False]
    assert {line.job_ids[0]: line.star for line in europe.lines} == {2: True, 3: False}
    assert europe.stars
    assert not india.stars


# --- merging: exact duplicates only ------------------------------------------------------------


def test_exact_duplicates_merge_into_one_line() -> None:
    same = {"title": "Software Development Engineer II", "company_slug": "amazon", "description_hash": "abc"}
    rows = [row(1, 82, **same), row(2, 86, **same)]
    [line] = section(build_digest(rows, TODAY), INDIA).lines
    assert line.job_ids == (1, 2)
    assert line.duplicates == 1
    assert (line.score, line.url) == (86, "https://example.com/jobs/2")  # the best one's link


def test_same_title_and_city_but_different_description_stay_separate() -> None:
    sde2 = {"title": "Software Development Engineer II", "company_slug": "amazon", "company": "Amazon"}
    rows = [row(1, 82, description_hash="aaa", **sde2), row(2, 86, description_hash="bbb", **sde2)]
    lines = section(build_digest(rows, TODAY), INDIA).lines
    assert [line.job_ids for line in lines] == [(2,), (1,)]
    assert all(line.duplicates == 0 for line in lines)


@pytest.mark.parametrize(
    "change", [{"city": "Hyderabad"}, {"title": "SDE III"}, {"company_slug": "other"}], ids=str
)
def test_any_other_difference_keeps_postings_apart(change: dict[str, str]) -> None:
    rows = [row(1, description_hash="same"), replace(row(2, description_hash="same"), **change)]
    assert len(section(build_digest(rows, TODAY), INDIA).lines) == 2


def test_jobs_without_a_description_hash_never_merge() -> None:
    rows = [row(1, description_hash=None, title="X"), row(2, description_hash=None, title="X")]
    assert len(section(build_digest(rows, TODAY), INDIA).lines) == 2


def test_every_merged_id_counts_as_emailed() -> None:
    rows = [row(1, description_hash="h", title="X"), row(2, description_hash="h", title="X"), row(3)]
    assert build_digest(rows, TODAY).job_ids == {1, 2, 3}  # type: ignore[union-attr]


# --- lines -------------------------------------------------------------------------------------


def test_a_job_the_ai_could_not_rank_is_not_shown_or_counted() -> None:
    assert build_digest([row(1, 60, model=RULE_MODEL)], TODAY) is None
    digest = build_digest([row(1, 60, model=RULE_MODEL), row(2, 80)], TODAY)
    assert digest is not None
    assert (digest.job_ids, digest.waiting, digest.subject) == ({2}, 0, "1 new: 1 Tier 1")


@pytest.mark.parametrize("fit", ["Medium", "Low"])
def test_an_unranked_identical_posting_counts_as_the_ranked_one(fit: str) -> None:
    rows = [
        row(1, 70, model=RULE_MODEL, fit=fit, title="X", description_hash="h"),
        row(2, 60, title="X", description_hash="h"),
    ]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    assert digest.job_ids == {1, 2}  # never emailed a second time
    [line] = section(digest, INDIA).lines
    assert line.score == 60  # the AI's score, not the rough one


def test_a_ranking_alert_makes_an_email_and_comes_first() -> None:
    alert = "AI ranking failed: OpenAI credit is empty, 40 jobs are waiting."
    alone = build_digest([], TODAY, ("other",), rank_alert=alert)
    assert alone is not None
    assert (alone.subject, alone.warnings, alone.rank_alert) == ("AI ranking failed", (alert, "other"), True)
    with_job = build_digest([row(1, 80)], TODAY, rank_alert=alert)
    assert with_job is not None
    assert with_job.subject == "1 new: 1 Tier 1"
    assert build_digest([], TODAY, ("other",)) is None  # any other warning still sends nothing alone


def test_order_is_score_then_newest() -> None:
    rows = [
        row(1, 80, posted_at=datetime(2026, 11, 1, tzinfo=UTC)),
        row(2, 80, posted_at=datetime(2026, 11, 25, tzinfo=UTC)),
        row(3, 80, posted_at=None),
        row(4, 90),
    ]
    assert [line.job_ids[0] for line in section(build_digest(rows, TODAY), INDIA).lines] == [4, 2, 1, 3]


def test_location_text() -> None:
    digest = build_digest([row(1), row(2, city=None, country="IN", location_raw="India")], TODAY)
    assert [line.location for line in section(digest, INDIA).lines] == ["Bengaluru, IN", "IN"]


@pytest.mark.parametrize(
    ("min_yoe", "max_yoe", "text"),
    [(3, None, "3+ yrs"), (2, 12, "2\u201312 yrs"), (5, 5, "5+ yrs"), (None, None, "YOE n/a")],
)
def test_yoe_text(min_yoe: int | None, max_yoe: int | None, text: str) -> None:
    assert yoe_text(min_yoe, max_yoe) == text


def test_days_since() -> None:
    assert days_since(datetime(2026, 11, 20, tzinfo=UTC), TODAY) == 7
    assert days_since(None, TODAY) is None
    assert days_since(datetime(2026, 11, 28, tzinfo=UTC), TODAY) == 0  # never negative


# --- subject -----------------------------------------------------------------------------------


def test_subject_counts_lines_after_merging() -> None:
    rows = [row(i) for i in range(6)] + [row(10 + i, country="GB", city="London") for i in range(3)]
    rows.append(row(99, description_hash="hash-0", title="Software Engineer 0"))  # duplicate of row 0
    assert build_digest(rows, TODAY).subject == "9 new: 9 Tier 1"  # type: ignore[union-attr]


def test_subject_leaves_out_empty_sections() -> None:
    assert build_digest([row(1), row(2)], TODAY).subject == "2 new: 2 Tier 1"  # type: ignore[union-attr]


def test_nothing_new_means_no_digest() -> None:
    assert build_digest([], TODAY) is None


# --- Tier 1 Startups: Can apply / Outreach only ------------------------------------------------------


def startup(job_id: int, score: int = 60, **changes: object) -> DigestRow:
    fields: dict[str, object] = {"tier": "T1_STARTUP", "visa_label": "Unknown", "company": "Bolna"}
    return row(job_id, score, **(fields | changes))


@pytest.mark.parametrize(
    ("country", "location_raw", "expected", "tag"),
    [
        ("IN", "Bengaluru", STARTUP_CAN, None),
        ("GB", "London, UK", STARTUP_CAN, None),  # a Europe hub
        (None, "Remote - India", STARTUP_CAN, None),
        (None, "Remote", STARTUP_CAN, "Remote (unspecified)"),  # bare remote: Can apply, labelled
        (None, "Moonbase Alpha", STARTUP_CAN, LOCATION_UNCLEAR),  # unreadable: never Outreach only
        ("US", "San Francisco", STARTUP_OUTREACH, None),
        ("ES", "Remote Spain", STARTUP_OUTREACH, None),  # Spain is not a Europe hub country
        ("SG", "Singapore", STARTUP_OUTREACH, None),
    ],
)
def test_startup_section_and_tag(
    country: str | None, location_raw: str, expected: str, tag: str | None
) -> None:
    digest = build_digest([startup(1, country=country, city=None, location_raw=location_raw)], TODAY)
    assert digest is not None
    assert [s.name for s in digest.sections] == [expected]
    [line] = digest.sections[0].lines
    assert line.tag == tag


def test_startup_lines_carry_the_visa_label_and_tier_1_lines_do_not() -> None:
    rows = [row(1), startup(2, visa_label="India-based")]
    digest = build_digest(rows, TODAY)
    assert [line.visa for line in section(digest, INDIA).lines] == [None]  # Tier 1 output unchanged
    assert [line.visa for line in section(digest, STARTUP_CAN).lines] == ["India-based"]
    assert [line.tag for line in section(digest, INDIA).lines] == [None]


def test_tier_1_in_the_us_is_still_left_out_but_a_us_startup_is_outreach() -> None:
    rows = [row(1, country="US", city="Seattle", location_raw="Seattle, WA"), startup(2, country="US")]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    assert [(s.name, s.lines[0].job_ids) for s in digest.sections] == [(STARTUP_OUTREACH, (2,))]


def test_low_startup_jobs_are_left_out() -> None:
    assert build_digest([startup(1, 45)], TODAY) is None


def test_section_order_and_subject_with_startups() -> None:
    rows = [
        startup(1, country="US"),
        startup(2),  # Bengaluru
        row(3, country="IE", city="Dublin"),
        row(4),
        startup(5, country="US", title="Backend Engineer"),
    ]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    assert [s.name for s in digest.sections] == [INDIA, EUROPE, STARTUP_CAN, STARTUP_OUTREACH]
    assert digest.subject == "5 new: 2 Tier 1, 3 Startup"


def test_startup_sections_follow_the_high_medium_rule() -> None:
    rows = [startup(i, 90, country="US") for i in range(2)] + [
        startup(10 + i, 70 - i, country="US") for i in range(12)
    ]
    outreach = section(build_digest(rows, TODAY), STARTUP_OUTREACH)
    assert (len(outreach.full), len(outreach.compact)) == (2 + MEDIUM_FULL, 2)


# --- at most MAX_LINES lines in one email --------------------------------------------------------


def shown(digest: object) -> list[int]:
    assert digest is not None
    return [line.job_ids[0] for s in digest.sections for line in s.lines]  # type: ignore[attr-defined]


def test_exactly_the_limit_leaves_nothing_waiting() -> None:
    digest = build_digest([row(i) for i in range(MAX_LINES)], TODAY)
    assert digest is not None
    assert (digest.count, digest.waiting, digest.waiting_text) == (MAX_LINES, 0, None)


def test_the_limit_is_shared_by_the_sections_high_first_then_score() -> None:
    india = [row(i, 60 + i % 10) for i in range(30)]  # Medium
    europe = [row(100 + i, 76 + i % 20, country="IE", city="Dublin") for i in range(30)]  # High
    digest = build_digest(india + europe, TODAY)
    assert digest is not None
    assert section(digest, EUROPE).count == 30  # every High, although Europe comes second
    kept = section(digest, INDIA).lines
    assert len(kept) == MAX_LINES - 30
    left_out = {i for i in range(30)} - {line.job_ids[0] for line in kept}
    assert min(line.score for line in kept) >= max(60 + i % 10 for i in left_out)
    assert digest.subject == "40 new: 40 Tier 1"  # what is shown, not what waits


def test_high_goes_before_a_better_scored_medium() -> None:
    rows = [row(i, 70, fit="High") for i in range(MAX_LINES)] + [row(99, 74)]
    digest = build_digest(rows, TODAY)
    assert 99 not in shown(digest)
    assert digest is not None
    assert digest.waiting_ids == {99}


def test_a_tier_1_backlog_leaves_room_for_the_best_startup_jobs() -> None:
    rows = [row(i, 95) for i in range(200)] + [startup(1000 + i, 50 + i) for i in range(15)]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    startups = [i for i in shown(digest) if i >= 1000]
    assert startups == [1014 - n for n in range(STARTUP_LINES)]  # the best of them
    assert digest.count == MAX_LINES


def test_startup_places_not_needed_go_to_tier_1_and_the_other_way_round() -> None:
    few = build_digest([row(i, 95) for i in range(60)] + [startup(1000, 50)], TODAY)
    assert few is not None
    assert (section(few, INDIA).count, section(few, STARTUP_CAN).count) == (MAX_LINES - 1, 1)
    many = build_digest([row(i, 95) for i in range(5)] + [startup(1000 + i, 60) for i in range(60)], TODAY)
    assert many is not None
    assert (section(many, INDIA).count, section(many, STARTUP_CAN).count) == (5, MAX_LINES - 5)


def test_waiting_jobs_are_not_emailed_and_come_next_until_none_is_left() -> None:
    rows = [row(i, 50 + i % 45) for i in range(90)] + [startup(1000 + i, 60) for i in range(5)]
    seen: list[int] = []
    waiting = []
    while digest := build_digest([r for r in rows if r.job_id not in seen], TODAY):
        assert not digest.job_ids & digest.waiting_ids
        assert len(digest.job_ids) + len(digest.waiting_ids) == len(rows) - len(seen)
        seen += digest.job_ids
        waiting.append(digest.waiting)
    assert waiting == [55, 15, 0]
    assert sorted(seen) == sorted(r.job_id for r in rows)  # each once


def test_identical_postings_are_one_line_and_wait_together() -> None:
    rows = [row(i, 90) for i in range(MAX_LINES)]
    rows += [row(100 + i, 60, title="Same", description_hash="same") for i in range(3)]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    assert digest.waiting_text == "1 more job is waiting for the next email"
    assert digest.waiting_ids == {100, 101, 102}
