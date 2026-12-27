"""The rendered digest: a snapshot of fixed data, escaping, and the email-safe rules.

Regenerate the snapshot after an intended template change:
    UPDATE_SNAPSHOTS=1 uv run pytest tests/digest/test_render.py
"""

import os
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

from jobagent.digest.render import days_text, render_digest, render_text, write_digest
from jobagent.digest.select import Digest, DigestRow, build_digest
from jobagent.pipeline.rank import RULE_MODEL

SNAPSHOT = Path(__file__).resolve().parents[1] / "fixtures" / "digest_snapshot.html"
TODAY = date(2026, 11, 27)


def row(job_id: int, score: int, **changes: object) -> DigestRow:
    base = DigestRow(
        job_id=job_id,
        score=score,
        fit="High" if score >= 75 else "Medium" if score >= 50 else "Low",
        reason=f"Same backend stack and level; reason {job_id}.",
        model="gpt-5.4-mini",
        title=f"Backend Engineer {job_id}",
        company="Examplecorp",
        company_slug="examplecorp",
        us_transfer_path=True,
        country="IN",
        city="Bengaluru",
        location_raw="Bengaluru, India",
        min_yoe=3,
        max_yoe=None,
        posted_at=datetime(2026, 11, 27 - job_id % 7, tzinfo=UTC),
        url=f"https://jobs.example.com/{job_id}",
        description_hash=f"h{job_id}",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def fixed_digest() -> Digest:
    rows = [
        row(1, 91, title="Software Engineer II", max_yoe=6, min_yoe=2),
        row(2, 84, posted_at=None),
        row(3, 84, description_hash="dup", title="Platform Engineer"),
        row(4, 80, description_hash="dup", title="Platform Engineer"),  # identical posting of 3
        *(row(10 + i, 73 - i) for i in range(12)),  # 12 Medium: 10 full, 2 compact
        row(30, 60, model=RULE_MODEL, reason="Rule score (no LLM): years fit, 2 of your main stack."),
        row(40, 88, company="Beta Pay", country="IE", city="Dublin", us_transfer_path=True),
        row(41, 66, company="Gamma", country="GB", city="London", us_transfer_path=False, min_yoe=None),
    ]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    return digest


def test_snapshot() -> None:
    html = render_digest(fixed_digest())
    if os.environ.get("UPDATE_SNAPSHOTS") == "1" or not SNAPSHOT.exists():
        SNAPSHOT.write_text(html, encoding="utf-8")
    assert html == SNAPSHOT.read_text(encoding="utf-8")


def test_fixed_digest_shape() -> None:
    digest = fixed_digest()
    assert digest.subject == "18 new: 18 Tier 1"
    india, europe = digest.sections
    assert (len(india.full), len(india.compact)) == (13, 3)  # 3 High + top 10 Medium; 3 compact
    assert len(europe.full) == 2
    assert len(digest.job_ids) == 19  # the merged duplicate's id counts too


def test_every_line_has_its_parts() -> None:
    html = render_digest(fixed_digest())
    assert ">91<" in html  # score badge
    assert "Examplecorp &middot; Software Engineer II" in html
    assert "Bengaluru, IN &middot; 2\u20136 yrs &middot; 1 day ago" in html
    assert "Same backend stack and level; reason 1." in html
    assert 'href="https://jobs.example.com/1"' in html
    assert "posted date n/a" in html
    assert "+1 identical posting" in html
    assert "YOE n/a" in html


def test_rule_fallback_rows_say_rule_score() -> None:
    html = render_digest(fixed_digest())
    assert html.count("rule score") == 1


def test_compact_rows_have_no_reason() -> None:
    html = render_digest(fixed_digest())
    compact = html.split("More Medium matches")[1].split("Tier 1 — Europe")[0]
    assert "reason" not in compact
    assert compact.count("Apply</a>") == 3
    assert "Rule score (no LLM)" not in compact


def test_star_and_legend_in_europe_only() -> None:
    html = render_digest(fixed_digest())
    india, europe = html.split("Tier 1 — Europe")
    assert "&#9733;" not in india
    assert "US transfer path" in europe
    assert europe.count("&#9733;") == 2  # the legend and Beta Pay's line, not Gamma's


def test_untrusted_text_is_escaped() -> None:
    attack = row(1, 90, title="<script>alert(1)</script>", reason='"><img src=x onerror=alert(1)>')
    digest = build_digest([attack], TODAY)
    assert digest is not None
    html = render_digest(digest)
    assert "<script>" not in html
    assert "<img" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_email_safe_html() -> None:
    html = render_digest(fixed_digest())
    assert "<style" not in html  # inline CSS only
    assert "<link" not in html  # no external CSS
    assert "<img" not in html  # no images
    assert "<script" not in html
    assert "max-width:600px" in html
    assert re.search(r'<meta name="viewport"', html)


def test_days_text() -> None:
    assert [days_text(d) for d in (None, 0, 1, 9)] == ["posted date n/a", "today", "1 day ago", "9 days ago"]


def test_write_digest_creates_the_file(tmp_path: Path) -> None:
    path = write_digest(fixed_digest(), tmp_path / "out" / "digest.html")
    assert path.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")


def test_plain_text_part_mirrors_the_lines() -> None:
    from jobagent.digest.render import render_text

    text = render_text(fixed_digest())
    assert text.startswith("18 new: 18 Tier 1\n")
    assert "91 High  Examplecorp - Software Engineer II" in text
    assert "    https://jobs.example.com/1" in text
    assert "[rule score]" in text
    assert "More Medium matches (3):" in text
    assert "* Beta Pay - Backend Engineer 40" in text  # star in Europe
    assert "<" not in text  # no HTML


def test_a_big_backlog_digest_stays_under_gmails_clip_limit() -> None:
    # Gmail clips HTML over ~102 KB. 171 lines like the first real backlog: the best 40, the rest wait.
    title = "Software Development Engineer II, Team"
    rows = [row(i, 80 + i % 15, title=f"{title} {i} Platform") for i in range(60)]
    rows += [row(100 + i, 64 - i % 14, title=f"{title} {i}") for i in range(101)]
    rows += [row(300 + i, 70, country="IE", city="Dublin") for i in range(10)]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    assert (digest.count, digest.waiting) == (40, 131)
    assert len(render_digest(digest).encode()) < 60 * 1024


def test_the_waiting_line_is_in_both_parts_and_only_when_jobs_wait() -> None:
    digest = build_digest([row(i, 80) for i in range(43)], TODAY)
    assert digest is not None
    text = "3 more jobs are waiting for the next emails"
    assert render_digest(digest).count(text) == 1
    assert render_text(digest).splitlines()[2] == text
    assert "waiting" not in render_digest(fixed_digest()) + render_text(fixed_digest())


def test_title_only_rows_say_so_in_html_and_text() -> None:
    from jobagent.digest.render import render_text

    rows = [
        row(1, 91, title_only=True, description_hash=None),
        row(2, 60, title_only=True, description_hash=None),  # Medium: a compact row
        *(row(10 + i, 73 - i) for i in range(10)),  # push row 2 into the compact list
        row(3, 88),
    ]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    html = render_digest(digest)
    assert html.count("ranked on title only") == 2  # once on the full line, once on the compact row
    text = render_text(digest)
    assert text.count("[ranked on title only]") == 2
    assert "91 High [ranked on title only]  Examplecorp - Backend Engineer 1" in text


def test_rows_with_a_description_have_no_title_only_label() -> None:
    assert "ranked on title only" not in render_digest(fixed_digest())


def startup_digest() -> Digest:
    rows = [
        row(50, 70, tier="T1_STARTUP", visa_label="India-based", company="Bolna"),
        row(51, 65, tier="T1_STARTUP", visa_label="Unknown", country=None, city=None, location_raw="Remote"),
        row(52, 60, tier="T1_STARTUP", visa_label="No sponsorship", country="US", city="New York"),
    ]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    return digest


def test_startup_lines_show_the_visa_label_and_tag_in_html_and_text() -> None:
    digest = startup_digest()
    html, text = render_digest(digest), render_text(digest)
    for part in (html, text):
        assert "Tier 1 Startups" in part
        assert "Visa: India-based" in part
        assert "Visa: No sponsorship" in part
        assert "[Remote (unspecified)]" in part
    assert "Bengaluru, IN | Visa: India-based | 3+ yrs" in text


def test_tier_1_lines_have_no_visa_label() -> None:
    html, text = render_digest(fixed_digest()), render_text(fixed_digest())
    assert "Visa:" not in html
    assert "Visa:" not in text


# --- pay and warnings (Brick 27) -------------------------------------------------------------------


def test_pay_text_first_then_the_structured_salary() -> None:
    dash, bullet, pound = chr(0x2013), chr(0x2022), chr(0xA3)
    board_pay = f"$150K {dash} $275K {bullet} Offers Equity"
    rows = [
        row(1, 91, pay_text=board_pay, salary=(150_000, 275_000, "USD")),
        row(2, 90, salary=(90_000, 150_000, "GBP")),
        row(3, 89, posted_at=datetime(2026, 11, 26, tzinfo=UTC)),
    ]
    digest = build_digest(rows, TODAY)
    assert digest is not None
    pay = {line.job_ids[0]: line.pay for line in digest.sections[0].lines}
    salary = f"{pound}90K{dash}{pound}150K"
    assert pay == {1: board_pay, 2: salary, 3: None}
    html, text = render_digest(digest), render_text(digest)
    assert f"&middot; {salary} &middot;" in html
    assert f"| 3+ yrs | {salary} | " in text
    assert "| 3+ yrs | 1 day ago" in text  # no pay: nothing in between


def test_warning_above_the_sections() -> None:
    warning = "YC job pages: ycombinator.com has blocked the last 3 runs (403). Check the site."
    digest = build_digest([row(1, 91)], TODAY, warnings=(warning,))
    assert digest is not None
    html, text = render_digest(digest), render_text(digest)
    assert html.index(warning) < html.index("Tier 1 — India")
    assert f"Warning: {warning}" in text.splitlines()[3]
    assert "Warning" not in render_text(fixed_digest())  # none by default
