"""The "Your commands" block: first in the email, errors named, my text and company names escaped."""

from datetime import date

from jobagent.digest.render import CLOSED_NOTE, REPLY_FIX, render_digest, render_text
from jobagent.digest.select import CompanyLine, Digest, ReplyBlock, ReplyLine, build_digest

BLOCK = ReplyBlock(
    (
        ReplyLine(
            False, "no company 9 in that email", typed="skip 9 <b>x</b>", email="Sat 26 Dec morning email"
        ),
        ReplyLine(True, "Tom & Co is closed until 25 Jan 2027.", typed="snooze 2", closes=True),
    ),
    (1,),
)


def digest(replies: ReplyBlock) -> Digest:
    found = build_digest(
        [],
        date(2026, 12, 26),
        warnings=("Something is slow.",),
        hot=[CompanyLine(1, "Acme")],
        commands=True,
        replies=replies,
    )
    assert found is not None
    return found


def test_the_block_opens_the_email_in_both_parts() -> None:
    for text in (render_digest(digest(BLOCK)), render_text(digest(BLOCK))):
        order = [
            text.index(part)
            for part in (
                "Your commands (1 applied, 1 not applied)",
                "skip 9",
                "snooze 2",
                "slow",
                "1. Acme",
            )
        ]
        assert order == sorted(order)
        assert "(Sat 26 Dec morning email)" in text
        assert REPLY_FIX in text
        assert text.count(CLOSED_NOTE) == 1


def test_text_is_escaped() -> None:
    html = render_digest(digest(BLOCK))
    assert "<b>x</b>" not in html
    assert "Tom &amp; Co" in html


def test_without_errors_there_is_no_fix_line_and_without_replies_no_block() -> None:
    applied = render_text(digest(ReplyBlock(BLOCK.lines[1:], (1,))))
    assert "Your commands (1 applied)" in applied
    assert REPLY_FIX not in applied
    assert "Your commands" not in render_digest(digest(ReplyBlock()))


def test_a_refused_reply_has_no_typed_line() -> None:
    text = render_text(digest(ReplyBlock((ReplyLine(False, "A reply was ignored."),), (1,))))
    assert "NOT applied - A reply was ignored." in text
    assert CLOSED_NOTE not in text
    assert REPLY_FIX not in text


def test_commands_alone_make_no_digest() -> None:
    assert build_digest([], date(2026, 12, 26), replies=BLOCK) is None
