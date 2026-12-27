"""Hot signals and Take your shot in the email: order, numbers, hints, escaping, size. Invented data.

tests/fixtures/digest_startups_snapshot.html is a full sample digest: open it in a browser or on a
phone. Regenerate after an intended change: UPDATE_SNAPSHOTS=1 uv run pytest tests/digest
"""

import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from jobagent.db import signals
from jobagent.db.models import Job
from jobagent.digest import select as select_module
from jobagent.digest.render import CLIP_NOTE, COMMAND_HINT, render_digest, render_text
from jobagent.digest.select import MAX_LINES, CompanyLine, Digest, RoleNews, build_digest, subject_for
from jobagent.digest.startups import FreshSignal, role_news, signal_text, web_url
from tests.digest.test_render import row

SNAPSHOT = Path(__file__).resolve().parents[1] / "fixtures" / "digest_startups_snapshot.html"
TODAY = date(2026, 11, 27)
NOW = datetime(2026, 11, 27, 1, 20, tzinfo=UTC)
FOOTER = "Matched against: Engineer II at Examplecorp · maps, logistics, billing · CV updated 3 Nov 2026"


def role(
    news: str, title: str, code: int, location: str = "Bengaluru, IN", visa: str = "India-based"
) -> RoleNews:
    return RoleNews(news, title, location, visa, f"J{code}", f"https://jobs.example.com/{code}")


def company(
    company_id: int, name: str, one_liner: str, size: int | None, batch: str, why: str, **more: Any
) -> CompanyLine:
    """An invented startup with its own links."""
    slug = name.lower().replace(" ", "-")
    return CompanyLine(
        company_id=company_id,
        name=name,
        one_liner=one_liner,
        team_size=size,
        yc_batch=batch,
        why_you=why,
        yc_url=f"https://www.ycombinator.com/companies/{slug}",
        website=f"https://{slug}.example",
        **more,
    )


SHOT = company(
    1,
    "Pallet Pilot",
    "Live tracking for cold-chain freight",
    12,
    "W26",
    "Your event pipeline handled 40k updates a second, the same problem as live pallet tracking.",
    angle="Ask how they keep late sensor readings from rewriting a delivery's history.",
    roles=2,
    news=(role("First engineering role 2 days ago", "Founding Backend Engineer", 611),),
)
SHOTS = [
    SHOT,
    company(
        2,
        "Quarry Maps",
        "Drone surveys that measure stockpiles",
        6,
        "S25",
        "You cut map tile rendering from 9 seconds to 1, and their surveys are large map tiles.",
        angle="Offer an idea for showing a 2 GB survey on a site manager's phone.",
        roles=0,
    ),
    company(
        3,
        "Tidewater Grid",
        "Battery scheduling for small utilities",
        28,
        "W24",
        "Your billing scheduler ran 3 million timed jobs a day; so does battery dispatch.",
        angle="Ask what happens to the schedule when a price feed arrives ten minutes late.",
        roles=1,
        signal="team 21 to 28",
    ),
    company(
        4,
        "Clinic Loop",
        "Referral tracking between clinics",
        None,
        "S24",
        "You built partner integrations with retries and audit logs: most of referral tracking.",
        angle="Mention how you handled partners who changed their format without telling anyone.",
        roles=3,
        news=(role("New role today", "Senior Integrations Engineer", 640, "London, GB", "Unknown"),),
    ),
    company(
        5,
        "Fern Robotics",
        "Greenhouse robots that prune tomatoes",
        41,
        "W23",
        "Your vehicle telemetry service is the same shape as a fleet backend for robots.",
        angle="Ask how a robot catches up after a greenhouse loses its connection overnight.",
        roles=4,
        news=(
            role("New role 1 day ago", "Fleet Backend Engineer", 652, "Amsterdam, NL", "Unknown"),
            role("New role 3 days ago", "Platform Engineer", 655, "Remote", "Remote OK"),
        ),
    ),
]
HOTS = [
    company(
        11,
        "Ledger Lane",
        "Month-end close for restaurant groups",
        17,
        "W25",
        "You rebuilt a reconciliation job that had to balance to the cent, which is month-end close.",
        signal="team 12 to 17",
    ),
    company(
        12,
        "Orchard OS",
        "Harvest planning for fruit growers",
        9,
        "S26",
        "Your forecasting service turned noisy sensor feeds into a daily plan, as a harvest needs.",
        news=(role("New role 1 day ago", "Senior Backend Engineer", 701),),
    ),
    company(
        13,
        "Beacon Freight",
        "Customs paperwork for small importers",
        33,
        "S23",
        "Your document pipeline handled the same mix of forms and late corrections.",
        news=(
            role("New role 2 days ago", "Platform Engineer", 712, "Dublin, IE", "Unknown"),
            role("New role 2 days ago", "Backend Engineer, Filings", 713, "Remote", "Remote OK"),
        ),
    ),
    company(
        14,
        "Mosaic Pay",
        "Payouts for tile and stone contractors",
        4,
        "F26",
        "You ran the payout ledger that they are about to build.",
        news=(
            role(
                "First engineering role 3 days ago", "Founding Engineer", 725, "London, GB", "Sponsors visa"
            ),
        ),
    ),
    company(
        15,
        "Kite Labs",
        "Wind forecasts for crane operators",
        3,
        "W26",
        "You served model predictions to field crews on poor connections, as a crane site has.",
        signal="in the new YC W26 batch",
    ),
]


def shots(n: int = 5) -> list[CompanyLine]:
    return SHOTS[:n]


def hots(n: int = 5) -> list[CompanyLine]:
    return HOTS[:n]


def full_digest(*, commands: bool = True) -> Digest:
    rows = [
        row(1, 91),
        row(40, 88, company="Beta Pay", country="IE", city="Dublin"),
        row(50, 70, tier="T1_STARTUP", visa_label="India-based", company="Gamma"),
        row(52, 60, tier="T1_STARTUP", visa_label="Unknown", company="Delta", country="US", city="Austin"),
    ]
    digest = build_digest(rows, TODAY, hot=hots(), shots=shots(), footer=FOOTER, commands=commands)
    assert digest is not None
    return digest


def test_snapshot() -> None:
    html = render_digest(full_digest())
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.write_text(html, encoding="utf-8")
    assert html == SNAPSHOT.read_text(encoding="utf-8")


def test_order_of_the_sections_in_html_and_text() -> None:
    names = ["Tier 1 — India", "Tier 1 — Europe", "Hot signals", "Tier 1 Startups — Can apply"]
    names += ["Tier 1 Startups — Outreach only", "Take your shot", "Matched against"]
    for body in (render_digest(full_digest()), render_text(full_digest())):
        places = [body.index(name) for name in names]
        assert places == sorted(places)


def test_one_number_sequence_across_both_sections_companies_only() -> None:
    digest = full_digest()
    assert [n for n, _, _ in digest.items] == list(range(1, 11))
    assert {kind for _, kind, _ in digest.items} == {"company"}
    assert [ref for _, _, ref in digest.items] == [11, 12, 13, 14, 15, 1, 2, 3, 4, 5]
    for body in (render_digest(digest), render_text(digest)):
        assert "1. Ledger Lane" in body
        assert "6. Pallet Pilot" in body
        assert "10. Fern Robotics" in body


def test_a_suggestion_shows_all_its_parts() -> None:
    digest = build_digest([], TODAY, shots=[SHOT])
    assert digest is not None
    html, text = render_digest(digest), render_text(digest)
    facts = "12 people · YC W26 · 2 matching roles"
    for part in (SHOT.one_liner, SHOT.why_you, SHOT.angle, facts):
        assert str(part) in html.replace("&#39;", "'")
        assert str(part) in text
    for link in (SHOT.yc_url, SHOT.website):
        assert f'href="{link}"' in html
        assert str(link) in text


def test_each_role_shows_its_place_visa_code_and_link() -> None:
    digest = build_digest([], TODAY, hot=[replace(HOTS[2], more_news=2)])
    assert digest is not None
    html, text = render_digest(digest), render_text(digest)
    assert '<a href="https://jobs.example.com/712" style="color:#2563eb;">Platform Engineer</a>' in html
    assert "Dublin, IE &middot; Visa: Unknown &middot; J712" in html
    assert (
        "New role 2 days ago: Platform Engineer | Dublin, IE | Visa: Unknown | J712"
        " | Link: https://jobs.example.com/712"
    ) in text
    for body in (html, text):
        assert "J713" in body
        assert "+2 more" in body


def test_the_sample_repeats_no_text_or_link() -> None:
    lines = SHOTS + HOTS
    for name in ("name", "one_liner", "why_you", "yc_url", "website"):
        values = [getattr(line, name) for line in lines]
        assert len(set(values)) == len(lines), name


def test_command_hints_only_when_on() -> None:
    on, off = full_digest(), full_digest(commands=False)
    assert render_digest(on).count(COMMAND_HINT) == render_text(on).count(COMMAND_HINT) == 2
    assert "Reply:" not in render_digest(off) + render_text(off)


def test_sections_are_absent_when_empty() -> None:
    digest = build_digest([row(1, 91)], TODAY)
    assert digest is not None
    body = render_digest(digest) + render_text(digest)
    for name in ("Hot signals", "Take your shot", "Matched against"):
        assert name not in body


def test_a_digest_of_companies_only_and_its_subject() -> None:
    digest = build_digest([], TODAY, hot=hots(2), shots=shots(3))
    assert digest is not None
    assert digest.subject == "3 to reach out to · 2 startups with news"
    assert "Scores:" not in render_digest(digest) + render_text(digest)
    assert full_digest().subject == "4 new: 2 Tier 1, 2 Startup · 5 to reach out to · 5 startups with news"
    assert subject_for([], hot=1) == "1 startup with news"


def test_injected_html_is_escaped_everywhere() -> None:
    bad = "<script>alert(1)</script>"
    news = (RoleNews(bad, bad, bad, bad, "J1", f'https://x.example/"{bad}'),)
    line = replace(SHOT, news=news, name=bad, one_liner=bad, signal=bad, why_you=bad, angle=bad, yc_batch=bad)
    digest = build_digest([], TODAY, hot=[line], shots=[line], footer=bad)
    assert digest is not None
    html = render_digest(digest)
    assert "<script" not in html
    assert html.count("&lt;script&gt;") == 23  # 11 per company, 1 footer


def test_a_company_with_nothing_but_a_name_renders() -> None:
    bare = CompanyLine(company_id=1, name="Bare")
    digest = build_digest([], TODAY, hot=[bare], shots=[replace(bare, company_id=2, roles=0)])
    assert digest is not None
    html, text = render_digest(digest), render_text(digest)
    for body in (html, text):
        assert "size unknown" not in body
        assert "people" not in body
        assert "0 matching roles" in body
        assert "None" not in body
        assert "Why you" not in body


@pytest.mark.parametrize(
    ("size", "facts"), [(0, "YC W27"), (None, "YC W27"), (1, "1 person · YC W27"), (2, "2 people · YC W27")]
)
def test_a_size_of_zero_or_unknown_is_not_shown(size: int | None, facts: str) -> None:
    line = CompanyLine(company_id=1, name="Bare", team_size=size, yc_batch="W27")
    assert line.facts == facts
    digest = build_digest([], TODAY, hot=[line], shots=[replace(line, company_id=2)])
    assert digest is not None
    for body in (render_digest(digest), render_text(digest)):
        assert "0 people" not in body
        assert "size unknown" not in body


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "https://[x", "data:text/html,x", "acme.example", "", None]
)
def test_only_web_links_are_links(url: str | None) -> None:
    assert web_url(url) is None


def test_web_link_kept() -> None:
    assert web_url(" https://acme.example/x ") == "https://acme.example/x"


# --- job codes ----------------------------------------------------------------------------------


def test_every_job_line_has_its_code_and_it_is_the_same_in_every_email() -> None:
    rows = [row(100 + i, 74 - i) for i in range(12)]  # 10 full, 2 compact
    first = build_digest(rows, TODAY)
    second = build_digest(rows[5:], date(2026, 12, 9), hot=hots(3))  # other lines, day and numbering
    assert first is not None
    assert second is not None
    for digest, ids in ((first, range(100, 112)), (second, range(105, 112))):
        for body in (render_digest(digest), render_text(digest)):
            for job_id in ids:
                assert body.count(f"J{job_id}") == 1


def test_a_merged_line_uses_its_lowest_id() -> None:
    rows = [row(7, 90, description_hash="d", title="X"), row(3, 80, description_hash="d", title="X")]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    assert [line.code for line in digest.sections[0].lines] == ["J3"]


# --- size ---------------------------------------------------------------------------------------


def big_digest(full: int, compact: int) -> Digest:
    """Longest texts seen in real data: why_you and angle 196, reason 169, one-liner 70 characters."""
    news = (role("New role 2 days ago", "t" * 70, 123456, "San Francisco, US", "No sponsorship"),) * 3
    long = replace(
        SHOT, one_liner="o" * 70, news=news, more_news=9, signal="s" * 60, why_you="w" * 196, angle="a" * 196
    )
    title = "Software Development Engineer II, Team Platform"
    rows = [row(1000 + i, 80 + i % 15, title=f"{title} {i}", reason="r" * 169) for i in range(full)]
    rows += [row(3000 + i, 74, title=f"{title} {i}", reason="r" * 169) for i in range(10)]
    rows += [row(5000 + i, 60, title=f"{title} {i}") for i in range(compact)]
    digest = build_digest(rows, TODAY, hot=[long] * 5, shots=[long] * 5, footer=FOOTER, commands=True)
    assert digest is not None
    return digest


def test_a_large_digest_with_every_section_full_is_under_gmails_limit() -> None:
    # A backlog: the 40 lines an email may hold, all in full, and every company text at its longest
    digest = big_digest(full=160, compact=60)
    assert digest.count == sum(len(s.full) for s in digest.sections) == MAX_LINES
    assert digest.waiting > 0
    html = render_digest(digest)
    assert len(html.encode()) < 100 * 1024
    assert CLIP_NOTE not in html


def test_an_email_over_the_limit_says_so_at_the_top(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(select_module, "MAX_LINES", 1000)  # 40 lines never get near it
    html = render_digest(big_digest(full=160, compact=0))
    assert len(html.encode()) > 100 * 1024
    note = CLIP_NOTE.replace('"', "&#34;")
    assert html.index(note) < html.index("Tier 1 — India")


# --- signals in plain words -----------------------------------------------------------------------


def fresh(kind: str, days: int, detail: str | None = None, job: Job | None = None) -> FreshSignal:
    return FreshSignal(kind, NOW - timedelta(days=days), detail, job)


def open_job(job_id: int, title: str) -> Job:
    return Job(
        id=job_id,
        title=title,
        city="Dublin",
        country="IE",
        location_raw="Dublin, Ireland",
        visa_label="Unknown",
        url=f"https://jobs.example.com/{job_id}",
    )


@pytest.mark.parametrize(
    ("found", "text"),
    [
        ([fresh(signals.TEAM_GROWTH, 1, "12 -> 17")], "team 12 to 17"),
        ([fresh(signals.NEW_BATCH, 1, "W26")], "in the new YC W26 batch"),
        ([fresh(signals.TEAM_GROWTH, 1)], "team is growing"),
        ([fresh(signals.NEW_ROLE, 0, "SDE", open_job(1, "SDE"))], None),  # a role has its own line
        ([], None),
    ],
)
def test_signal_text(found: list[FreshSignal], text: str | None) -> None:
    assert signal_text(found) == text


def test_roles_newest_first_and_one_line_per_job() -> None:
    old, new = open_job(1, "Old"), open_job(2, "New")
    found = [
        fresh(signals.NEW_ROLE, 3, "Old", old),
        fresh(signals.NEW_ROLE, 0, "New", new),
        fresh(signals.FIRST_ENG_POST, 3, "Old", old),  # one job, two signals: one role
    ]
    first, second = role_news(found, NOW)
    assert first == RoleNews(
        "New role today", "New", "Dublin, IE", "Unknown", "J2", "https://jobs.example.com/2"
    )
    assert (second.news, second.title, second.code) == ("First engineering role 3 days ago", "Old", "J1")


def test_a_long_job_title_is_cut_to_one_line() -> None:
    [news] = role_news([fresh(signals.NEW_ROLE, 0, None, open_job(1, "Engineer\n" * 40))], NOW)
    assert "\n" not in news.title
    assert len(news.title) <= 70
