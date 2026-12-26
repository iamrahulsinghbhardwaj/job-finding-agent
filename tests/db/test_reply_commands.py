"""Reply commands against the test database: which digest, what each does, once only, and the next digest's
block. Fake inbox and mailer, no network."""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from jobagent.core.settings import Settings
from jobagent.db import commands as store
from jobagent.db import digest_items, outreach, repo
from jobagent.db import suggest as suggest_store
from jobagent.db.models import Command, Company, IngestRun, Outreach, Run
from jobagent.digest.replies import reply_block
from jobagent.jobs import run as run_module
from jobagent.jobs.run import commands_step
from jobagent.pipeline import commands
from jobagent.pipeline.commands import ReadReport, read_replies
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import startup
from tests.db.test_digest_send import add_jobs, status
from tests.db.test_digest_send import settings as settings
from tests.db.test_digest_startups import grow, lines, plain_text, step
from tests.mail_fakes import FakeMailer
from tests.reply_fakes import GOOD_AUTH, ME, FakeInbox, reply

pytestmark = needs_db

NOW = datetime(2026, 12, 26, 1, 20, tzinfo=UTC)  # 06:50 IST
DAY = timedelta(days=1)


def digest(session: Session, *names: str, at: datetime = NOW - DAY) -> str:
    """A sent digest whose numbers 1..N are these companies; returns its Message-ID."""
    run_id = repo.start_run(session)
    message_id = f"<jobagent-r{run_id}-abc123@jobagent.local>"
    repo.begin_digest(session, run_id, [], message_id)
    items = [(n, "company", company(session, name)) for n, name in enumerate(names, 1)]
    digest_items.record_items(session, run_id, items)
    session.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(digest_status="sent", digest_attempted_at=at, digest_gmail_id=f"gm-digest-{run_id}")
    )
    return message_id


def company(session: Session, slug: str) -> int:
    found = session.scalar(select(Company.id).where(Company.slug == slug))
    return found if found is not None else startup(session, slug)


def read(session: Session, *messages: dict, now: datetime = NOW) -> ReadReport:
    return read_replies(session, FakeInbox(*messages), ME, now)


def texts(session: Session) -> list[tuple[bool, str]]:
    return [(line.ok, line.text) for line in reply_block(session).lines]


def rows(session: Session, slug: str) -> list[Outreach]:
    session.expire_all()
    return list(outreach.history(session, company(session, slug)))


def in_state(session: Session, slug: str, state: str) -> None:
    """An outreach row moved step by step to `state`."""
    row = outreach.suggest(session, company(session, slug), now=NOW - DAY, score={"final": 1})
    path = [outreach.DRAFTED, outreach.SENT, outreach.FOLLOWED_UP, outreach.REPLIED]
    if state != outreach.SUGGESTED:
        for each in path[: path.index(state) + 1]:
            outreach.advance(session, row.id, each, now=NOW - DAY)


# --- each command ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "line", "after", "days"),
    [
        (None, "draft 1", "suggested", None),
        ("suggested", "draft 1", "suggested", None),
        (None, "skip 1 stack", "closed", 60),
        ("suggested", "skip 1", "closed", 60),
        ("drafted", "skip 1", "closed", 60),
        ("sent", "skip 1", "closed", 60),
        (None, "snooze 1", "closed", 30),
        ("suggested", "snooze 1", "closed", 30),
        ("drafted", "snooze 1", "closed", 30),
        ("sent", "snooze 1", "closed", 60),  # contacted: never under 60 days
        ("followed_up", "snooze 1", "closed", 60),
        ("replied", "snooze 1", "closed", 60),
        ("drafted", "sent 1", "sent", None),
        ("sent", "replied 1", "replied", None),
        ("followed_up", "replied 1", "replied", None),
    ],
)
def test_valid_moves(session: Session, before: str | None, line: str, after: str, days: int | None) -> None:
    to = digest(session, "acme")
    if before:
        in_state(session, "acme", before)
    report = read(session, reply("m1", line, to=to))
    assert (report.applied, report.errors) == (1, 0)
    [row] = rows(session, "acme")
    assert row.status == after
    assert row.cool_off_until == (NOW + timedelta(days=days) if days else None)
    assert (row.draft_requested_at == NOW) is line.startswith("draft")
    [(ok, text)] = texts(session)
    assert ok
    assert "Acme" in text


@pytest.mark.parametrize(
    ("before", "line", "says"),
    [
        ("drafted", "draft 1", "already has a draft"),
        ("sent", "draft 1", "already wrote"),
        ("replied", "draft 1", "already wrote"),
        (None, "sent 1", "no draft for Acme yet"),
        ("suggested", "sent 1", "no draft for Acme yet"),
        ("sent", "sent 1", "already marked as sent"),
        ("followed_up", "sent 1", "already marked as sent"),
        (None, "replied 1", "no email to Acme is recorded"),
        ("suggested", "replied 1", "no email to Acme is recorded"),
        ("drafted", "replied 1", "Send this first: sent 1"),
        ("replied", "replied 1", "already marked as replied"),
    ],
)
def test_invalid_moves_are_plain_errors(session: Session, before: str | None, line: str, says: str) -> None:
    to = digest(session, "acme")
    if before:
        in_state(session, "acme", before)
    report = read(session, reply("m1", line, to=to))
    assert (report.applied, report.errors, report.failure) == (0, 1, None)
    assert [r.status for r in rows(session, "acme")] == ([before] if before else [])
    [(ok, text)] = texts(session)
    assert not ok
    assert says in text


def test_a_reason_is_stored_and_an_unclear_one_does_not_block_the_skip(session: Session) -> None:
    to = digest(session, "acme", "beta", "gamma")
    read(session, reply("m1", "skip 1 wrong Location\nskip 2 too small\nskip 3 stack or stage", to=to))
    row = session.scalars(select(Command)).one()
    assert row.parsed_json is not None
    assert [r["reason"] for r in row.parsed_json["results"]] == ["location", None, None]
    assert row.parsed_json["results"][0]["company_id"] == company(session, "acme")
    assert all(ok for ok, _ in texts(session))
    assert "use one of stack, domain, stage, location" in texts(session)[1][1]


def test_a_closed_company_stays_closed_and_only_gets_longer(session: Session) -> None:
    to = digest(session, "acme")
    read(session, reply("m1", "snooze 1\nskip 1\nsnooze 1\ndraft 1", to=to))
    found = texts(session)
    assert [ok for ok, _ in found] == [False, True, True, True]  # errors first
    assert "closed until 24 Feb 2027" in found[0][1]
    assert "already closed until 24 Feb 2027" in found[3][1]
    assert outreach.closed_until(session, company(session, "acme"), NOW) == NOW + timedelta(days=60)


def test_draft_reopens_an_expired_suggestion_and_never_expires_itself(session: Session) -> None:
    to = digest(session, "acme")
    outreach.suggest(session, company(session, "acme"), now=NOW - 20 * DAY)
    assert outreach.expire_stale(session, now=NOW - DAY)
    read(session, reply("m1", "draft 1", to=to))
    assert [r.status for r in rows(session, "acme")] == ["expired", "suggested"]
    assert outreach.expire_stale(session, now=NOW + 40 * DAY) == []
    read(session, reply("m2", "draft 1", to=to), now=NOW + DAY)
    assert rows(session, "acme")[1].draft_requested_at == NOW  # asked twice: unchanged
    assert "Draft already queued for Acme" in texts(session)[1][1]


@pytest.mark.parametrize("line", ["skip 1", "snooze 1"])
def test_a_closed_company_does_not_come_back(session: Session, line: str) -> None:
    to = digest(session, "acme")
    acme = company(session, "acme")
    grow(session, acme, NOW)  # fresh news after that digest
    assert [c.company_id for c in lines(session, NOW + DAY).hot] == [acme]
    assert [c.id for c in suggest_store.candidates(session, now=NOW + DAY)] == [acme]
    read(session, reply("m1", line, to=to))
    assert lines(session, NOW + DAY).hot == ()
    assert suggest_store.candidates(session, now=NOW + DAY) == []  # nor suggested


# --- which digest ------------------------------------------------------------------------------------


def test_numbers_belong_to_the_digest_replied_to(session: Session) -> None:
    old = digest(session, "old-one", "old-two", at=NOW - 3 * DAY)
    digest(session, "new-one", "new-two")
    read(session, reply("m1", "snooze 2", to=old))
    assert len(rows(session, "old-two")) == 1
    assert rows(session, "new-two") == []


def test_the_digest_is_found_by_references_thread_or_subject(session: Session) -> None:
    to = digest(session, "a", "b", "c")
    run_id = session.scalar(select(Run.id).where(Run.digest_rfc_message_id == to))
    report = read(
        session,
        reply("m1", "snooze 1", to="<mine@mail.example>", References=f"{to} <mine@mail.example>"),
        reply("m2", "snooze 2", to="<rewritten@mail.example>", thread=f"gm-digest-{run_id}"),
        reply("m3", "snooze 3", Subject=f"Re: 3 startups with news [r{run_id}]"),
    )
    assert (report.applied, report.errors) == (3, 0)
    assert all(rows(session, name) for name in ("a", "b", "c"))


def test_another_databases_digest_is_never_guessed(session: Session) -> None:
    to = digest(session, "acme")
    run_id = session.scalar(select(Run.id).where(Run.digest_rfc_message_id == to))
    other = f"<jobagent-r{run_id}-ffffff@jobagent.local>"
    read(session, reply("m1", "snooze 1", to=other, Subject=f"Re: news [r{run_id}]"))
    assert rows(session, "acme") == []
    assert texts(session) == [(False, commands.UNKNOWN_DIGEST)]


def test_a_mail_that_is_no_reply_is_an_error_only_with_a_command(session: Session) -> None:
    digest(session, "acme")
    read(session, reply("m1", "hello there"), reply("m2", "snooze 1"))
    assert texts(session) == [(False, commands.UNKNOWN_DIGEST)]
    assert rows(session, "acme") == []


def test_unknown_numbers_say_so_and_name_the_email(session: Session) -> None:
    to, empty = digest(session, "a", "b"), digest(session)
    read(session, reply("m1", "skip 9", to=to), reply("m2", "skip 1", to=empty))
    first, second = reply_block(session).lines
    assert (first.typed, first.email) == ("skip 9", "Fri 25 Dec morning email")
    assert first.text == "no company 9 in that email, it has 1 to 2"
    assert second.text == "that email has no numbered companies"


# --- who sent it --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sender", "auth", "reason", "told"),
    [
        ("Other <other@example.com>", GOOD_AUTH, "sender_mismatch", commands.OTHER_ADDRESS),
        ("Other <other@example.com>", None, "sender_mismatch", None),
        (ME, None, "dkim_missing", commands.UNVERIFIED),
        (ME, GOOD_AUTH.replace("pass", "fail"), "dkim_fail", commands.UNVERIFIED),
        (ME, GOOD_AUTH.replace("example.com", "evil.test"), "dkim_fail", commands.UNVERIFIED),
        (ME, GOOD_AUTH.replace("mx.google.com", "mx.evil.test"), "dkim_missing", commands.UNVERIFIED),
    ],
)
def test_only_a_verified_reply_from_me_counts(
    session: Session, sender: str, auth: str | None, reason: str, told: str | None
) -> None:
    to = digest(session, "acme")
    report = read(session, reply("m1", "snooze 1", to=to, sender=sender, auth=auth))
    assert report.rejected == {reason: 1}
    assert report.applied == 0
    assert rows(session, "acme") == []
    assert [text for _, text in texts(session)] == ([told] if told else [])
    assert all(row.raw_text == "" for row in session.scalars(select(Command)))


def test_an_out_of_office_reply_is_ignored(session: Session) -> None:
    to = digest(session, "acme")
    message = reply("m1", "I am away. draft 1", to=to, **{"Auto-Submitted": "auto-replied"})
    assert read(session, message).automatic == 1
    assert texts(session) == []
    assert read(session, message).automatic == 0  # not read again


# --- several lines, once only, crashes --------------------------------------------------------------------


def test_one_bad_line_does_not_stop_the_others(session: Session) -> None:
    to = digest(session, "a", "b", "c")
    text = (
        "Hi\nsnooze 1\ndance 9\nskip 7\n\nSKIP  3 stage\nThanks\n\nOn Fri, 25 Dec 2026, Bot wrote:\n> skip 2"
    )
    report = read(session, reply("m1", text, to=to))
    assert (report.applied, report.errors) == (2, 2)
    assert [len(rows(session, name)) for name in ("a", "b", "c")] == [1, 0, 1]


def test_a_reply_without_a_command_says_so(session: Session) -> None:
    to = digest(session, "acme")
    read(session, reply("m1", "Thanks!", to=to))
    assert texts(session) == [(False, commands.NO_COMMAND)]


def test_too_many_commands_are_cut_with_an_error(session: Session) -> None:
    to = digest(session, "acme")
    read(session, reply("m1", "snooze 1\n" * (commands.MAX_COMMANDS + 5), to=to))
    found = texts(session)
    assert len(found) == commands.MAX_COMMANDS + 1
    assert "only 30 commands per email" in found[0][1]


def test_the_same_message_is_applied_once(session: Session) -> None:
    to = digest(session, "acme")
    inbox = FakeInbox(reply("m1", "snooze 1", to=to))
    assert read_replies(session, inbox, ME, NOW).applied == 1
    assert read_replies(session, inbox, ME, NOW + DAY).replies == 0
    assert inbox.read == ["m1"]
    [row] = rows(session, "acme")
    assert row.cool_off_until == NOW + timedelta(days=30)


class Crash(BaseException):
    """The process dies."""


def test_a_crash_between_apply_and_mark_neither_loses_nor_repeats(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    to = digest(session, "acme", "beta")
    session.commit()
    message = reply("m1", "snooze 1\ndraft 2", to=to)

    def die(*_: object) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(store, "mark_applied", die)
        with pytest.raises(Crash):
            read(session, message)
    session.rollback()
    assert rows(session, "acme") == []
    assert store.handled_ids(session, ["m1"]) == set()

    assert read(session, message).applied == 2
    assert len(rows(session, "acme")) == len(rows(session, "beta")) == 1


def test_a_broken_message_waits_and_the_others_apply(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    to = digest(session, "acme", "beta")
    session.commit()
    messages = (reply("m1", "snooze 1", to=to), reply("m2", "snooze 2", to=to))
    real = store.record_command

    def broken(session: Session, gmail_id: str, text: str) -> int | None:
        if gmail_id == "m1":
            raise RuntimeError("private text")
        return real(session, gmail_id, text)

    with monkeypatch.context() as patch:
        patch.setattr(store, "record_command", broken)
        report = read(session, *messages)
    assert (report.applied, report.failed, report.failure) == (1, 1, "RuntimeError")
    assert "private" not in report.summary()
    assert read(session, *messages).applied == 1
    assert len(rows(session, "acme")) == 1


def test_messages_apply_in_the_order_i_sent_them(session: Session) -> None:
    to = digest(session, "acme")
    in_state(session, "acme", "drafted")
    report = read(session, reply("m1", "sent 1", to=to), reply("m2", "replied 1", to=to))
    assert report.applied == 2


def test_a_gmail_error_keeps_what_was_applied(session: Session) -> None:
    to = digest(session, "acme", "beta")
    inbox = FakeInbox(reply("m1", "snooze 1", to=to), reply("m2", "snooze 2", to=to))
    inbox.broken = {"m1"}  # an unreadable message does not hold up the newer one
    report = read_replies(session, inbox, ME, NOW)
    assert (report.applied, report.failed, report.failure) == (1, 1, "Gmail read failed: HTTP 500")
    inbox.broken = set()
    assert read_replies(session, inbox, ME, NOW).applied == 1


def test_reading_stops_when_gmail_fails_twice_in_a_row(session: Session) -> None:
    to = digest(session, "acme")
    inbox = FakeInbox(*(reply(f"m{i}", "snooze 1", to=to) for i in range(5)))
    inbox.broken = {f"m{i}" for i in range(5)}
    assert read_replies(session, inbox, ME, NOW).failed == 2
    assert inbox.read == ["m0", "m1"]


# --- the run step ------------------------------------------------------------------------------------------


def test_the_step_logs_and_prints_counts_only(
    session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    to = digest(session, "acme")
    inbox = FakeInbox(reply("m1", "skip 1 stack\ndance 9", to=to))
    with caplog.at_level(logging.DEBUG):
        line = commands_step(session, settings, lambda _: inbox)
    assert line == "commands: 1 replies, 1 applied, 1 errors, 0 rejected, 0 automatic"
    assert inbox.queries == [f"from:{ME} newer_than:14d"]
    for private in (ME, "skip 1", "Acme", "stack"):
        assert private not in caplog.text + line
    assert session.scalars(select(IngestRun.status).where(IngestRun.name == store.INGEST_NAME)).all() == [
        "ok"
    ]


def test_commands_off_reads_nothing(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMANDS_ENABLED", "false")
    inbox = FakeInbox()
    assert commands_step(session, Settings(), lambda _: inbox) == run_module.COMMANDS_OFF
    assert inbox.queries == []


def test_missing_settings_and_a_broken_client_do_not_raise(session: Session, settings: Settings) -> None:
    assert commands_step(session, Settings(digest_to=None)).startswith(
        "commands: not read, missing DIGEST_TO"
    )

    def broken(_: Settings) -> FakeInbox:
        raise RuntimeError("secret")

    assert commands_step(session, settings, broken) == "commands: failed (RuntimeError)"


def test_three_failed_runs_put_a_warning_in_the_digest(session: Session, settings: Settings) -> None:
    failing = FakeInbox(fail=True)
    mailer = FakeMailer()
    for i, warned in ((1, False), (2, False), (3, True)):
        line = commands_step(session, settings, lambda _: failing)
        assert line.startswith("commands: failed (Gmail search failed: HTTP 503)")
        add_jobs(session, str(i))
        assert step(session, settings, mailer)[1] == 0  # the jobs still go out
        assert ("Your reply commands could not all be read" in plain_text(mailer)) is warned


# --- the block in the next digest --------------------------------------------------------------------


def test_results_wait_for_a_digest_and_show_once(session: Session, settings: Settings) -> None:
    to = digest(session, "acme")
    read(session, reply("m1", "snooze 1\nskip 9", to=to))
    mailer = FakeMailer(fail_sends=1)
    assert step(session, settings, mailer)[0] == [
        "digest: no new jobs, no email"
    ]  # commands alone send nothing
    assert mailer.send_calls == 0

    add_jobs(session, "1")
    step(session, settings, mailer, dry_run=True)  # a preview marks nothing
    assert len(texts(session)) == 2
    _, code, failed = step(session, settings, mailer)
    assert code == 1
    assert status(session, failed) == repo.DIGEST_FAILED
    assert len(texts(session)) == 2  # not delivered: shown again

    step(session, settings, mailer)
    body = plain_text(mailer)
    assert "Your commands (1 applied, 1 not applied)" in body
    assert body.index("skip 9") < body.index("snooze 1") < body.index("Tier 1 — India")
    assert texts(session) == []
    add_jobs(session, "2")
    step(session, settings, mailer)
    assert "Your commands" not in plain_text(mailer)


def test_a_bug_in_the_block_costs_a_warning_not_the_jobs(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    to = digest(session, "acme")
    read(session, reply("m1", "snooze 1", to=to))
    add_jobs(session, "1")

    def broken(_: Session) -> None:
        raise ValueError("private")

    mailer = FakeMailer()
    with monkeypatch.context() as patch:
        patch.setattr(run_module, "reply_block", broken)
        out, code, _ = step(session, settings, mailer)
    assert code == 0
    assert "commands block: failed (ValueError)" in out
    assert f"Warning: {run_module.REPLIES_FAILED}" in plain_text(mailer)
    assert len(texts(session)) == 1  # still waiting
