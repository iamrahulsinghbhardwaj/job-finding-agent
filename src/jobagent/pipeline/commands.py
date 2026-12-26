"""Reply commands: "draft 2", "skip 3 stack", "snooze 1", "sent 2", "replied 2", one per line (HLD §8).

read_replies() runs first in every full sending run. It searches the bot inbox for mail from DIGEST_TO and
accepts only an exact From match with Gmail's own DKIM pass (adapters/email_alerts.verify). A number
belongs to the digest that was replied to, never to the latest one.

Each message is one transaction: its row, everything its commands change and their results. The Gmail id is
unique, so it is applied once; a crash leaves nothing behind and the next run applies it whole. One bad line
is that line's error; the other lines still apply.

COMMANDS is the table: (verb, kind of target) -> what to do. A new command, also one on a job code ("applied
J482"), is a new entry; the parser does not change.

Reply text, names and reasons are private: they go to the database and the email, never to a log. ReadReport
holds counts only.
"""

import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from difflib import get_close_matches
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jobagent.adapters.email_alerts import OK, SENDER_MISMATCH, AlertInbox, AlertMessage, header_value, verify
from jobagent.core.clock import aware
from jobagent.db import commands as store
from jobagent.db import digest_items, outreach
from jobagent.db.models import Company, DigestItem, Run
from jobagent.digest.gmail import MailError
from jobagent.pipeline.reply_text import new_lines
from jobagent.pipeline.suggest import IST

WINDOW_DAYS = 14  # how far back replies are searched
LIST_LIMIT = 100
MAX_UNREAD = 2  # messages in a row that Gmail fails to give: stop until the next run
MAX_COMMANDS = 30  # per message
SHOWN_CHARS = 60  # of a typed line in the digest
SKIP_REASONS = ("stack", "domain", "stage", "location")
NUMBER = "number"  # a company's number in the digest
JOB = "job"  # a job code, J482

NO_COMMAND = "No command found in your reply. Write them above the quoted email, one per line, like: snooze 2"
UNVERIFIED = "A reply was ignored: Gmail could not verify that it came from you. Send it again."
OTHER_ADDRESS = "A reply was ignored: it came from another address than the one this digest is sent to."
UNKNOWN_DIGEST = (
    "Commands were ignored: that email is not a reply to a digest I know. Reply to the digest itself."
)


# --- the grammar -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Parsed:
    verb: str
    kind: str  # NUMBER or JOB
    target: int
    rest: str


class CommandError(Exception):
    """A line that cannot be applied. The message is plain words for the email."""


_LINE = re.compile(r"^([a-z]+)[\s:#-]*(j?)(\d{1,9})\b[\s.,:;!-]*(.*)$")
_FIRST_WORD = re.compile(r"^[a-z]+")
_MAX_STRAY_NUMBER = 9999  # "Mobile 98765 43210" in a signature is no command
_MAX_STRAY_WORDS = 3
_INSIDE = re.compile(r"\b([a-z]+) #?(\d{1,4})[.!]?$")  # "please skip 3"
_MAX_INSIDE_WORDS = 5


def parse(line: str, verbs: frozenset[str]) -> Parsed | None:
    """A command, or None for ordinary text ("Thanks!"). Raises CommandError for a line that looks like a
    command but is none: a known or nearly known verb without a target, or "<word> <number>"."""
    text = line.casefold().lstrip("-*•· ").strip()
    match = _LINE.match(text)
    first = _FIRST_WORD.match(text)
    verb = match.group(1) if match else first.group() if first else ""
    if verb in verbs:
        if match is None:
            raise CommandError(f"{verb} needs the number of a company, like: {verb} 2")
        return Parsed(verb, JOB if match.group(2) else NUMBER, int(match.group(3)), match.group(4).strip())
    near = get_close_matches(verb, sorted(verbs), n=1, cutoff=0.8) if verb else []
    if near:
        raise CommandError(f"unknown command. Did you mean {near[0]}?")
    inside = _INSIDE.search(text)
    if inside and inside.group(1) in verbs and len(text.split()) <= _MAX_INSIDE_WORDS:
        raise CommandError(f"start the line with the command: {inside.group(1)} {inside.group(2)}")
    if match is None:
        return None
    if match.group(2):
        raise CommandError("commands for jobs (J codes) are not available yet")
    stray = int(match.group(3)) <= _MAX_STRAY_NUMBER and len(text.split()) <= _MAX_STRAY_WORDS
    if stray and not re.search(r"\d", match.group(4)):  # "Tel: 1234 5678" is no command
        raise CommandError("unknown command. Use draft, skip or snooze")
    return None


# --- what each command does ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Context:
    session: Session
    run_id: int  # the run whose digest was replied to
    now: datetime


@dataclass(frozen=True)
class Done:
    text: str
    company_id: int | None = None
    reason: str | None = None  # skip only


@dataclass(frozen=True)
class Command:
    apply: Callable[[Context, int, str], Done]
    digits: bool = False  # whether the rest of the line may hold digits (a date, later)


def _company(ctx: Context, number: int) -> Company:
    found = digest_items.resolve(ctx.session, ctx.run_id, number)
    if found is not None and isinstance(found.target, Company):
        return found.target
    count, known = ctx.session.execute(
        select(func.count(), func.count().filter(DigestItem.number == number)).where(
            DigestItem.run_id == ctx.run_id
        )
    ).one()
    if known:
        raise CommandError(f"company {number} is no longer in the database")
    if not count:
        raise CommandError("that email has no numbered companies")
    raise CommandError(f"no company {number} in that email, it has 1 to {count}")


def _status(ctx: Context, company: Company) -> str | None:
    row = outreach.open_outreach(ctx.session, company.id)
    return row.status if row is not None else None


def _draft(ctx: Context, number: int, _: str) -> Done:
    company = _company(ctx, number)
    status = _status(ctx, company)
    if status == outreach.DRAFTED:
        raise CommandError(f"{company.name} already has a draft")
    if status in outreach.CONTACTED:
        raise CommandError(f"you already wrote to {company.name}")
    until = outreach.closed_until(ctx.session, company.id, ctx.now)
    if status is None and until is not None:
        raise CommandError(f"{company.name} is closed until {_day(until)}")
    row = outreach.open_outreach(ctx.session, company.id)
    already = "already " if row is not None and row.draft_requested_at is not None else ""
    outreach.request_draft(ctx.session, company.id, now=ctx.now)
    text = (
        f"Draft {already}queued for {company.name}. Drafting is not built yet, so nothing is in your Gmail."
    )
    return Done(text, company.id)


def _skip(ctx: Context, number: int, rest: str) -> Done:
    company = _company(ctx, number)
    named = [r for r in SKIP_REASONS if re.search(rf"\b{r}\b", rest)]
    reason = named[0] if len(named) == 1 else None
    text = _end(ctx, company, outreach.COOL_OFF_DAYS)
    if reason:
        text += f" Reason: {reason}."
    elif rest:
        text += f" No reason stored: use one of {', '.join(SKIP_REASONS)}."
    return Done(text, company.id, reason)


def _snooze(ctx: Context, number: int, _: str) -> Done:
    company = _company(ctx, number)
    return Done(_end(ctx, company, outreach.SNOOZE_DAYS), company.id)


def _end(ctx: Context, company: Company, days: int) -> str:
    before = outreach.closed_until(ctx.session, company.id, ctx.now)
    contacted = days < outreach.COOL_OFF_DAYS and _status(ctx, company) in outreach.CONTACTED
    until = outreach.end_with_cool_off(ctx.session, company.id, now=ctx.now, days=days)
    already = "already " if before == until else ""
    why = f" ({outreach.COOL_OFF_DAYS} days, because you already contacted them)" if contacted else ""
    return f"{company.name} is {already}closed until {_day(until)}{why}."


def _sent(ctx: Context, number: int, _: str) -> Done:
    company = _company(ctx, number)
    status = _status(ctx, company)
    if status in outreach.CONTACTED:
        raise CommandError(f"{company.name} is already marked as sent")
    if status != outreach.DRAFTED:
        raise CommandError(
            f"there is no draft for {company.name} yet. If you wrote to them yourself, send: skip {number}"
        )
    _advance(ctx, company, outreach.SENT)
    return Done(f"{company.name}: marked as sent.", company.id)


def _replied(ctx: Context, number: int, _: str) -> Done:
    company = _company(ctx, number)
    status = _status(ctx, company)
    if status == outreach.REPLIED:
        raise CommandError(f"{company.name} is already marked as replied")
    if status == outreach.DRAFTED:
        raise CommandError(
            f"the email to {company.name} is not marked as sent. Send this first: sent {number}"
        )
    if status not in outreach.CONTACTED:
        raise CommandError(f"no email to {company.name} is recorded")
    _advance(ctx, company, outreach.REPLIED)
    return Done(f"{company.name}: marked as replied.", company.id)


def _confirm(ctx: Context, number: int, _: str) -> Done:
    raise CommandError("confirm is not available yet")


def _advance(ctx: Context, company: Company, status: str) -> None:
    row = outreach.open_outreach(ctx.session, company.id)
    assert row is not None
    outreach.advance(ctx.session, row.id, status, now=ctx.now)


COMMANDS: Mapping[tuple[str, str], Command] = {
    ("draft", NUMBER): Command(_draft),
    ("skip", NUMBER): Command(_skip),
    ("snooze", NUMBER): Command(_snooze),
    ("sent", NUMBER): Command(_sent),
    ("replied", NUMBER): Command(_replied),
    ("confirm", NUMBER): Command(_confirm, digits=True),  # "confirm 4 t1_startup"
}


def apply_line(
    ctx: Context, line: str, table: Mapping[tuple[str, str], Command] = COMMANDS
) -> dict[str, Any] | None:
    """One line's result, ready to store; None for ordinary text."""
    result: dict[str, Any] = {"line": _short(line), "run_id": ctx.run_id}
    try:
        parsed = parse(line, frozenset(verb for verb, _ in table))
        if parsed is None:
            return None
        result |= {"verb": parsed.verb, "kind": parsed.kind, "target": parsed.target}
        command = table.get((parsed.verb, parsed.kind))
        if command is None:
            raise CommandError(
                "commands for jobs (J codes) are not available yet"
                if parsed.kind == JOB
                else f"{parsed.verb} needs a job code, like: {parsed.verb} J482"
            )
        if not command.digits and re.search(r"\d", parsed.rest):
            raise CommandError("more than one number. Write one command per line")
        done = command.apply(ctx, parsed.target, parsed.rest)
    except CommandError as exc:
        return result | {"ok": False, "text": str(exc)}
    return result | {"ok": True, "text": done.text, "company_id": done.company_id, "reason": done.reason}


def _short(line: str) -> str:
    return line if len(line) <= SHOWN_CHARS else line[: SHOWN_CHARS - 1].rstrip() + "…"


def _day(when: datetime) -> str:
    return f"{aware(when).astimezone(IST):%-d %b %Y}"


# --- which digest was replied to -------------------------------------------------------------------------

_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
_OURS = re.compile(r"<jobagent-r\d+-[0-9a-f]+@jobagent\.local>")  # digest/gmail.new_message_id
_TOKEN = re.compile(r"\[r(\d{1,9})\]")  # digest/gmail.subject_token


def replied_run(session: Session, message: Mapping[str, Any]) -> Run | None:
    """The run whose digest this message answers: by our Message-ID, else by Gmail's thread (its id is the id
    of its first message, the digest), else by the subject token. One of our ids that this database does not
    know is another database's digest: no fallback, the numbers would mean other companies."""
    headers = (message.get("payload") or {}).get("headers") or []
    answered = _MESSAGE_ID.findall(header_value(headers, "In-Reply-To") or "")
    earlier = _MESSAGE_ID.findall(header_value(headers, "References") or "")
    for message_id in [*answered, *reversed(earlier)]:
        run = session.scalars(select(Run).where(Run.digest_rfc_message_id == message_id)).first()
        if run is not None:
            return run
        if _OURS.fullmatch(message_id):
            return None
    thread = message.get("threadId")
    if thread:
        run = session.scalars(select(Run).where(Run.digest_gmail_id == thread)).first()
        if run is not None:
            return run
    tokens = _TOKEN.findall(header_value(headers, "Subject") or "")
    if not tokens:
        return None
    return session.scalars(
        select(Run).where(Run.id == int(tokens[-1]), Run.digest_rfc_message_id.is_not(None))
    ).first()


def digest_name(run: Run) -> str:
    """ "Fri 26 Dec morning email" (IST)."""
    if run.digest_attempted_at is None:
        return "an earlier email"
    when = aware(run.digest_attempted_at).astimezone(IST)
    return f"{when:%a %-d %b} {'morning' if when.hour < 12 else 'evening'} email"


# --- reading the inbox -------------------------------------------------------------------------------------


@dataclass
class ReadReport:
    """Counts only (safe for public logs)."""

    replies: int = 0
    applied: int = 0
    errors: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    automatic: int = 0
    failed: int = 0  # messages rolled back by an unexpected error: tried again in the next run
    failure: str | None = None  # why reading stopped, or the error type of the last failed message

    @property
    def ok(self) -> bool:
        return self.failure is None

    def counts(self) -> dict[str, int]:
        return {
            "replies": self.replies,
            "applied": self.applied,
            "errors": self.errors,
            "rejected": sum(self.rejected.values()),
            "automatic": self.automatic,
            "failed": self.failed,
        }

    def summary(self) -> str:
        reasons = ", ".join(f"{name} {n}" for name, n in sorted(self.rejected.items()))
        text = (
            f"{self.replies} replies, {self.applied} applied, {self.errors} errors, "
            f"{sum(self.rejected.values())} rejected{f' ({reasons})' if reasons else ''}, "
            f"{self.automatic} automatic"
        )
        if self.failure is None:
            return f"commands: {text}"
        return f"commands: failed ({self.failure}); {self.failed} messages to retry; {text}"


def read_replies(session: Session, inbox: AlertInbox, address: str, now: datetime) -> ReadReport:
    """Apply every new reply, oldest first, committing after each. Never raises for a Gmail error or a broken
    message: the report says so."""
    report = ReadReport()
    try:
        listed = inbox.list_ids(f"from:{address} newer_than:{WINDOW_DAYS}d", LIST_LIMIT)
        handled = store.handled_ids(session, listed)
        unread = 0
        for gmail_id in reversed([i for i in listed if i not in handled]):  # listed newest first
            step = ReadReport()
            try:
                message = inbox.get(gmail_id)
            except MailError as exc:  # one unreadable message must not hold up the others
                report.failed += 1
                report.failure = str(exc)
                unread += 1
                if unread == MAX_UNREAD:
                    break  # Gmail is down: no waiting on a timeout for each
                continue
            unread = 0
            try:
                _handle(session, message, address, now, step)
                session.commit()
            except Exception as exc:  # the type only: a message can quote values
                session.rollback()
                report.failed += 1
                report.failure = type(exc).__name__
                continue
            _add(report, step)
    except MailError as exc:  # safe to log; the rest waits for the next run
        report.failure = str(exc)
    return report


def _add(report: ReadReport, step: ReadReport) -> None:
    report.replies += step.replies
    report.applied += step.applied
    report.errors += step.errors
    report.automatic += step.automatic
    report.rejected += step.rejected


def _handle(
    session: Session, message: Mapping[str, Any], address: str, now: datetime, report: ReadReport
) -> None:
    """One message, in the caller's transaction."""
    seen = AlertMessage.from_api(message)
    payload = message.get("payload") or {}
    if _automatic(payload):
        report.automatic += 1
        _refuse(session, seen.gmail_id, "", None)
        return
    verdict = verify(seen, address)
    run = replied_run(session, message)
    if verdict != OK:
        report.rejected[verdict] += 1
        if verdict != SENDER_MISMATCH:
            _refuse(session, seen.gmail_id, "", UNVERIFIED)
        elif run is not None and verify(seen, seen.sender) == OK:
            _refuse(session, seen.gmail_id, "", OTHER_ADDRESS)
        return  # never its text
    report.replies += 1
    lines = new_lines(payload)
    text = "\n".join(lines)
    if run is None:
        found = _has_command(lines)
        report.errors += found
        _refuse(session, seen.gmail_id, text, UNKNOWN_DIGEST if found else None)
        return
    row_id = store.record_command(session, seen.gmail_id, text)
    if row_id is None:
        return
    ctx = Context(session, run.id, now)
    results: list[dict[str, Any]] = []
    for line in lines:
        if len(results) == MAX_COMMANDS and _has_command([line]):
            results.append(
                {"line": _short(line), "run_id": run.id, "ok": False}
                | {"text": f"only {MAX_COMMANDS} commands per email. Send this and the lines below it again"}
            )
            break
        result = apply_line(ctx, line)
        if result is not None:
            results.append(result)
    if not results:
        store.mark_failed(session, row_id, NO_COMMAND)
        report.errors += 1
        return
    digest = digest_name(run)
    store.mark_applied(session, row_id, {"digest": digest, "results": results})
    report.applied += sum(1 for r in results if r["ok"])
    report.errors += sum(1 for r in results if not r["ok"])


def _refuse(session: Session, gmail_id: str, text: str, error: str | None) -> None:
    """Record a message that is not applied, so it is told (error) at most once and not read again."""
    row_id = store.record_command(session, gmail_id, text)
    if row_id is not None and error is not None:
        store.mark_failed(session, row_id, error)


def _has_command(lines: list[str]) -> bool:
    verbs = frozenset(verb for verb, _ in COMMANDS)
    for line in lines:
        try:
            if parse(line, verbs) is not None:
                return True
        except CommandError:
            return True
    return False


def _automatic(payload: Mapping[str, Any]) -> bool:
    """An out-of-office reply (RFC 3834, and Gmail's own vacation responder)."""
    headers = payload.get("headers") or []
    submitted = (header_value(headers, "Auto-Submitted") or "no").strip().lower()
    return submitted != "no" or header_value(headers, "X-Autoreply") is not None
