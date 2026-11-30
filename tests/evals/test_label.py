"""evals/label.py without a database: excerpts, cards, picking, pools, postings, CLI guards."""

import random
from collections import Counter

import pytest

from evals import label
from evals.label import Card, Postings, build_pools, pick_cards, render_card, requirements_excerpt, years_text
from evals.store import RANKED, REJECTED, RankedJob
from jobagent.core.models import JobDetail
from tests.evals.helpers import company, stored

AMAZON = """\
DESCRIPTION
Join the payments team. You will build services used by millions.

BASIC QUALIFICATIONS
- 3+ years of non-internship professional software development experience
- Experience programming with at least one software programming language

PREFERRED QUALIFICATIONS
- Experience with distributed systems
"""


# --- requirements excerpt ------------------------------------------------------------------------


def test_excerpt_takes_the_basic_qualifications_section_and_joins_bullets() -> None:
    assert requirements_excerpt(AMAZON) == (
        "3+ years of non-internship professional software development experience; "
        "Experience programming with at least one software programming language; "
        "PREFERRED QUALIFICATIONS; Experience with distributed systems"
    )


def test_excerpt_prefers_basic_over_preferred_even_when_preferred_comes_first() -> None:
    text = "Preferred qualifications\nKafka\nMinimum qualifications\nGo, 3 years\n"
    assert requirements_excerpt(text) == "Go, 3 years"


def test_excerpt_finds_other_headings() -> None:
    text = "About the team\nWe ship.\n\nWho you are:\n  • You write Go.\n  • You like on-call.\n"
    assert requirements_excerpt(text) == "You write Go.; You like on-call."
    assert requirements_excerpt("What you\u2019ll need\n* Python\n") == "Python"


def test_a_heading_word_inside_a_sentence_is_not_a_heading() -> None:
    text = "You have the chance to shape how millions of people pay online, at any scale you like.\nGo."
    assert requirements_excerpt(text, limit=40) == "(start of posting) You have the chance to shape how …"


def test_excerpt_falls_back_to_the_start_of_the_posting() -> None:
    assert (
        requirements_excerpt("We build things.\nCome join.")
        == "(start of posting) We build things.; Come join."
    )


def test_excerpt_is_cut_at_a_word_near_the_limit() -> None:
    text = "Requirements\n" + "word " * 200
    excerpt = requirements_excerpt(text)
    assert excerpt is not None
    assert excerpt.endswith(" …")
    assert len(excerpt) <= label.REQUIREMENTS_CHARS + 2


def test_empty_posting_has_no_excerpt() -> None:
    assert requirements_excerpt("") is None
    assert requirements_excerpt("  \n ") is None


def test_years_text() -> None:
    assert years_text(None, None) == "years not stated"
    assert years_text(3, None) == "3+ years"
    assert years_text(2, 5) == "2\u20135 years"
    assert years_text(4, 4) == "4+ years"


# --- cards ---------------------------------------------------------------------------------------


def ranked_card(job_id: str, fit: str = "High") -> Card:
    return Card(stored(job_id), RANKED, "Acme", "Same stack, right level.", fit)


def rejected_card(job_id: str, reason: str = "location") -> Card:
    return Card(stored(job_id, location="Austin, TX"), REJECTED, "Acme", None, reason)


def test_card_is_blind_by_default() -> None:
    text = render_card(ranked_card("1"), 1, 5, "Go, 3 years", show_reason=False)
    assert "Senior Backend Engineer" in text
    assert "Acme · Bengaluru, India · years not stated" in text
    assert "requirements: Go, 3 years" in text
    assert "https://example.com/acme/1" in text
    for hidden in ("Same stack", "High", "score", "reason", "ranked", "rejected"):
        assert hidden not in text


def test_ranked_and_rejected_cards_look_the_same() -> None:
    a = render_card(ranked_card("1"), 1, 5, "x", show_reason=False).splitlines()
    b = render_card(rejected_card("2"), 2, 5, "x", show_reason=False).splitlines()
    assert len(a) == len(b)
    assert [line.split(" ")[0] for line in a[2:]] == [line.split(" ")[0] for line in b[2:]]


def test_show_reason_adds_the_reason() -> None:
    assert "reason: Same stack, right level." in render_card(ranked_card("1"), 1, 1, "x", show_reason=True)
    assert "reason: (not ranked" in render_card(rejected_card("2"), 1, 1, "x", show_reason=True)


def test_missing_requirements_say_so() -> None:
    assert "requirements: not available" in render_card(ranked_card("1"), 1, 1, None, show_reason=False)


# --- picking -------------------------------------------------------------------------------------


def pools() -> tuple[list[Card], list[Card]]:
    ranked = [
        ranked_card(str(i), fit) for i, fit in enumerate(["High"] * 20 + ["Medium"] * 20 + ["Low"] * 20)
    ]
    rejected = [
        rejected_card(str(100 + i), reason) for i, reason in enumerate(["location"] * 30 + ["title"] * 5)
    ]
    return ranked, rejected


def test_pick_takes_the_rejected_share_and_spreads_both_pools() -> None:
    ranked, rejected = pools()
    cards = pick_cards(ranked, rejected, limit=30, rejected_pct=20, rng=random.Random(1))
    assert len(cards) == 30
    assert Counter(c.shown_as for c in cards) == {RANKED: 24, REJECTED: 6}
    assert Counter(c.group for c in cards if c.shown_as == RANKED) == {"High": 8, "Medium": 8, "Low": 8}
    assert Counter(c.group for c in cards if c.shown_as == REJECTED) == {"location": 3, "title": 3}
    assert len({c.key for c in cards}) == 30


def test_pick_default_share_is_ten_percent() -> None:
    ranked, rejected = pools()
    cards = pick_cards(ranked, rejected, limit=30, rejected_pct=label.REJECTED_PCT, rng=random.Random(1))
    assert sum(c.shown_as == REJECTED for c in cards) == 3


def test_pick_is_reproducible_and_mixed() -> None:
    ranked, rejected = pools()
    first = pick_cards(ranked, rejected, limit=20, rejected_pct=10, rng=random.Random(7))
    again = pick_cards(ranked, rejected, limit=20, rejected_pct=10, rng=random.Random(7))
    assert [c.key for c in first] == [c.key for c in again]
    assert [c.shown_as for c in first] != sorted(c.shown_as for c in first)  # shuffled together


def test_pick_with_small_pools_takes_what_there_is() -> None:
    cards = pick_cards(
        [ranked_card("1")], [rejected_card("2")], limit=30, rejected_pct=50, rng=random.Random(1)
    )
    assert {c.key for c in cards} == {("acme", "1"), ("acme", "2")}
    assert pick_cards([], [], limit=5, rejected_pct=10, rng=random.Random(1)) == []


def test_pick_zero_percent_has_no_rejected() -> None:
    ranked, rejected = pools()
    cards = pick_cards(ranked, rejected, limit=10, rejected_pct=0, rng=random.Random(1))
    assert all(c.shown_as == RANKED for c in cards)


# --- pools ---------------------------------------------------------------------------------------


def test_pools_skip_labelled_and_unknown_companies_and_keep_only_filter_rejected() -> None:
    registry = {"acme": company()}
    ranked = [
        RankedJob(stored("1"), "High", "r1"),
        RankedJob(stored("2"), "Low", "r2"),
        RankedJob(stored("3", slug="gone"), "High", "r3"),
    ]
    unranked = [
        stored("10", location="Austin, TX, United States"),  # rejected: location
        stored("11", title="Engineering Manager"),  # rejected: excluded word
        stored("12"),  # passes now: not a rejected card
    ]
    ranked_cards, rejected_cards = build_pools(ranked, unranked, registry, labelled={("acme", "2")})
    assert [(c.key, c.group, c.reason) for c in ranked_cards] == [(("acme", "1"), "High", "r1")]
    assert [(c.key[1], c.group, c.shown_as) for c in rejected_cards] == [
        ("10", "location", REJECTED),
        ("11", "excluded:manager", REJECTED),
    ]


# --- postings ------------------------------------------------------------------------------------


class FakeSource:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    async def get_details(self, job_id: str) -> JobDetail:
        self.calls.append(job_id)
        if self.fail:
            raise RuntimeError("boom")
        return JobDetail(source_job_id=job_id, description_text="Requirements\nGo\n")


async def test_postings_use_the_saved_text_first() -> None:
    postings = Postings(None, {"acme": company()})
    assert await postings.text(stored("1", text="Saved.")) == "Saved."


async def test_postings_fetch_once_when_nothing_was_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    source = FakeSource()
    built: list[str] = []

    def build(company: object, config: object, http: object) -> FakeSource:
        built.append(str(config))
        return source

    monkeypatch.setattr(label, "build_source", build)
    postings = Postings(object(), {"acme": company()})  # type: ignore[arg-type]
    job = stored("1")
    assert await postings.text(job) == "Requirements\nGo"
    assert await postings.text(job) == "Requirements\nGo"
    await postings.text(stored("2"))
    assert source.calls == ["1", "2"]
    assert len(built) == 1  # one source per company


async def test_postings_give_empty_text_when_the_fetch_fails_or_no_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(label, "build_source", lambda *_: FakeSource(fail=True))
    assert await Postings(object(), {"acme": company()}).text(stored("1")) == ""  # type: ignore[arg-type]
    assert await Postings(object(), {}).text(stored("1")) == ""  # type: ignore[arg-type]


# --- CLI -----------------------------------------------------------------------------------------


def test_label_refuses_to_run_in_ci(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CI", "true")
    assert label.main([]) == 2
    assert "run it locally" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [["--limit", "0"], ["--include-rejected", "101"], ["--include-rejected", "-1"]]
)
def test_label_rejects_bad_arguments(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        label._parse_args(argv)


def test_label_defaults() -> None:
    args = label._parse_args([])
    assert (args.limit, args.include_rejected, args.show_reason) == (30, 10, False)
