"""The reply-command grammar (pure)."""

from typing import Any, cast

import pytest

from jobagent.core.clock import now_utc
from jobagent.pipeline import commands
from jobagent.pipeline.commands import COMMANDS, JOB, NUMBER, Command, CommandError, Context, Done, parse

VERBS = frozenset(verb for verb, _ in COMMANDS)
CTX = Context(cast(Any, None), 1, now_utc())  # the grammar never touches the session


@pytest.mark.parametrize(
    ("line", "verb", "target", "rest"),
    [
        ("draft 3", "draft", 3, ""),
        ("  DRAFT   #3. ", "draft", 3, ""),
        ("snooze2", "snooze", 2, ""),
        ("Snooze: 2!", "snooze", 2, ""),
        ("- skip 4 - Stack", "skip", 4, "stack"),
        ("skip 4 wrong location", "skip", 4, "wrong location"),
        ("sent 1", "sent", 1, ""),
        ("Replied 12", "replied", 12, ""),
    ],
)
def test_valid_lines(line: str, verb: str, target: int, rest: str) -> None:
    parsed = parse(line, VERBS)
    assert parsed is not None
    assert (parsed.verb, parsed.kind, parsed.target, parsed.rest) == (verb, NUMBER, target, rest)


@pytest.mark.parametrize(
    "line", ["Thanks!", "Rahul", "see you on 26 December then", "Mobile 98765 43210", "Tel: 1234 5678", "👍"]
)
def test_ordinary_text_is_no_command(line: str) -> None:
    assert parse(line, VERBS) is None


@pytest.mark.parametrize(
    ("line", "says"),
    [
        ("skip", "needs the number"),
        ("snooze two", "needs the number"),
        ("snoze 2", "Did you mean snooze?"),
        ("dance 9", "unknown command"),
        ("please skip 3", "start the line with the command: skip 3"),
        ("applied J482", "not available yet"),
    ],
)
def test_near_commands_are_errors(line: str, says: str) -> None:
    with pytest.raises(CommandError, match=says.replace("?", r"\?")):
        parse(line, VERBS)


@pytest.mark.parametrize(
    ("line", "says"),
    [
        ("snooze 2, 3", "one command per line"),
        ("draft 2 skip 3", "one command per line"),
        ("skip J482", "not available yet"),
        ("confirm 4 t1_startup", "not available yet"),
    ],
)
def test_lines_that_parse_but_cannot_apply(line: str, says: str) -> None:
    result = commands.apply_line(CTX, line)
    assert result is not None
    assert result["ok"] is False
    assert says in result["text"]


def test_a_new_command_on_a_job_code_is_only_a_table_entry() -> None:
    seen: list[tuple[int, str]] = []

    def applied(_: Context, target: int, rest: str) -> Done:
        seen.append((target, rest))
        return Done("ok")

    table = {**COMMANDS, ("applied", JOB): Command(applied, digits=True)}
    result = commands.apply_line(CTX, "Applied j482 2026-12-20", table)
    assert result is not None
    assert result["ok"]
    assert (result["kind"], result["target"]) == (JOB, 482)
    assert seen == [(482, "2026-12-20")]
    wrong = commands.apply_line(CTX, "applied 3", table)
    assert wrong is not None
    assert "needs a job code" in wrong["text"]


def test_a_long_line_is_cut_for_the_email() -> None:
    result = commands.apply_line(CTX, "snooze " + "x" * 200)
    assert result is not None
    assert len(result["line"]) == commands.SHOWN_CHARS
