"""My own lines from a reply: quotes and signatures of the common mail apps are left out.

The HTML fixtures (tests/fixtures/replies) follow each app's known layout, with invented text. Every quoted
part and signature holds a command ("draft 8", "draft 9") that must never be read.
"""

from pathlib import Path

import pytest

from jobagent.pipeline.reply_text import new_lines
from tests.reply_fakes import payload

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "replies"


@pytest.mark.parametrize("app", ["gmail_web", "gmail_ios", "gmail_android", "apple_mail", "outlook"])
def test_html_only_replies(app: str) -> None:
    lines = new_lines(payload(html=(FIXTURES / f"{app}.html").read_text()))
    assert [line.lower() for line in lines] == ["snooze 2", "skip 3 stack"]


@pytest.mark.parametrize(
    "rest",
    [
        "On Sat, 26 Dec 2026 at 06:49, <bot@example.com> wrote:\n\n> draft 9",
        "On Sat, 26 Dec 2026 at 06:49, A Bot With A Long Name\n<bot@example.com> wrote:\n\n> draft 9",
        "On Sat, 26 Dec 2026 at 06:49, A Bot <\nbot@example.com>\nwrote:\ndraft 9",
        "Am Sa., 26. Dez. 2026 um 06:49 Uhr schrieb Bot:\n> draft 9",
        "-- \nTest Person\ndraft 9",
        "Sent from my iPhone\n\ndraft 9",
        "Get Outlook for iOS\ndraft 9",
        "________________________________\nFrom: Bot\ndraft 9",
        "-----Original Message-----\ndraft 9",
        "---------- Forwarded message ---------\ndraft 9",
    ],
)
def test_plain_text_ends_at_the_quote_or_signature(rest: str) -> None:
    assert new_lines(payload(f"snooze 2\r\n\r\n{rest}"))[0] == "snooze 2"
    assert "draft 9" not in new_lines(payload(f"snooze 2\n\n{rest}"))


def test_a_sentence_starting_with_on_does_not_eat_commands() -> None:
    text = "On it.\nskip 2\nOn Mon, 5 Jan 2026 at 06:49, Bot <bot@example.com> wrote:\n> draft 9"
    assert new_lines(payload(text)) == ["On it.", "skip 2"]


def test_plain_text_wins_and_an_empty_one_falls_back_to_html() -> None:
    assert new_lines(payload("snooze 1", "<p>snooze 2</p>")) == ["snooze 1"]
    assert new_lines(payload(" \n", "<p>snooze 2</p>")) == ["snooze 2"]


def test_odd_spaces_are_cleaned_and_text_below_a_quote_is_not_read() -> None:
    assert new_lines(payload("\u200b snooze\u00a0\u00a02 \n\n> old\n\ndraft 9")) == ["snooze 2"]


def test_an_empty_message() -> None:
    assert new_lines(payload()) == []
