"""Outreach: one cold-outreach thread per company, as a small state machine.

    suggested -> drafted -> sent -> followed_up -> replied -> closed
    (any open state can go to closed; sent can go straight to replied;
     suggested -> expired when no command came within EXPIRE_AFTER_DAYS)

The system only ever creates drafts: "drafted" and "followed_up" mean a draft (first email or the
one follow-up) is in my Gmail; "sent" means I sent it myself. At most one open (not closed or
expired) row per company, enforced by the database. Closing starts a cool-off (60 days by default)
during which the company is not suggested again; expiring starts a shorter one (30 days).
Unreviewed companies are never suggested.

The daily draft cap counts ALL drafts made since a time: first drafts (drafted_at) and follow-ups
(followed_up_at) alike.

My reply "draft N" sets draft_requested_at on a "suggested" row (request_draft): it waits there for the
draft and does not expire. Every datetime must be timezone-aware; naive ones raise.
Functions take a Session and never commit.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from jobagent.core.clock import aware
from jobagent.db.models import Company, Outreach

SUGGESTED = "suggested"
DRAFTED = "drafted"
SENT = "sent"
FOLLOWED_UP = "followed_up"
REPLIED = "replied"
CLOSED = "closed"
EXPIRED = "expired"
ENDED = (CLOSED, EXPIRED)  # a row in one of these is not open
COOL_OFF_DAYS = 60
EXPIRE_AFTER_DAYS = 14  # a suggestion with no command for this long expires
EXPIRED_COOL_OFF_DAYS = 30
SNOOZE_DAYS = 30
CONTACTED = ("sent", "followed_up", "replied")  # I wrote to them: never a cool-off under COOL_OFF_DAYS
CONFIRMED = "confirmed"

TRANSITIONS: Mapping[str, frozenset[str]] = {
    SUGGESTED: frozenset({DRAFTED, CLOSED, EXPIRED}),
    DRAFTED: frozenset({SENT, CLOSED}),
    SENT: frozenset({FOLLOWED_UP, REPLIED, CLOSED}),
    FOLLOWED_UP: frozenset({REPLIED, CLOSED}),
    REPLIED: frozenset({CLOSED}),
    CLOSED: frozenset(),
    EXPIRED: frozenset(),
}


class OutreachError(ValueError):
    """A move the state machine does not allow, or a company that cannot be suggested."""


def open_outreach(session: Session, company_id: int) -> Outreach | None:
    return session.scalars(
        select(Outreach).where(Outreach.company_id == company_id, Outreach.status.not_in(ENDED))
    ).first()


def open_company_ids(session: Session) -> set[int]:
    """Ids of companies with an open (not closed or expired) row."""
    return set(session.scalars(select(Outreach.company_id).where(Outreach.status.not_in(ENDED))))


def cooling_off(session: Session, as_of: datetime) -> set[int]:
    """Ids of companies still in a cool-off at `as_of`."""
    when = aware(as_of, "as_of")
    stmt = select(Outreach.company_id).where(Outreach.cool_off_until > when).distinct()
    return set(session.scalars(stmt))


def closed_cooling_off(session: Session, as_of: datetime) -> set[int]:
    """Only the cool-offs that started because I closed the outreach (a skip, a snooze, a contact), not
    those of a suggestion that expired unanswered: a fresh signal there is still news."""
    stmt = select(Outreach.company_id).where(
        Outreach.status == CLOSED, Outreach.cool_off_until > aware(as_of, "as_of")
    )
    return set(session.scalars(stmt.distinct()))


def suggest(
    session: Session, company_id: int, *, now: datetime, score: Mapping[str, Any] | None = None
) -> Outreach:
    """Open a "suggested" row (created_at = now). Refused for an unreviewed company, one with an
    open row, or one in a cool-off. `score`: the suggester's parts, stored in score_json."""
    when = aware(now, "now")
    status = session.scalar(select(Company.review_status).where(Company.id == company_id))
    if status is None:
        raise OutreachError(f"no company {company_id}")
    if status != CONFIRMED:
        raise OutreachError(f"company {company_id} is unreviewed: never suggested until confirmed")
    if open_outreach(session, company_id) is not None:
        raise OutreachError(f"company {company_id} already has an open outreach")
    if company_id in cooling_off(session, when):
        raise OutreachError(f"company {company_id} is in a cool-off")
    row = Outreach(company_id=company_id, status=SUGGESTED, last_action_at=when, created_at=when)
    if score is not None:  # left unset otherwise: SQL NULL (assigning None would store JSON null)
        row.score_json = dict(score)
    session.add(row)
    session.flush()
    return row


def advance(
    session: Session,
    outreach_id: int,
    status: str,
    *,
    now: datetime,
    gmail_draft_id: str | None = None,
    brief: Mapping[str, Any] | None = None,
) -> Outreach:
    """Move a row to `status` (not "closed": use close). Raises on a move the machine forbids."""
    when = aware(now, "now")
    if status == CLOSED:
        raise OutreachError("use close() to close an outreach (it sets the cool-off)")
    if status == EXPIRED:
        raise OutreachError("use expire_stale() to expire suggestions (it sets the cool-off)")
    row = _get(session, outreach_id)
    if status not in TRANSITIONS[row.status]:
        raise OutreachError(f"outreach {outreach_id}: {row.status} -> {status} is not allowed")
    row.status = status
    row.last_action_at = when
    if status == DRAFTED:
        row.drafted_at = when
    elif status == FOLLOWED_UP:
        row.followed_up_at = when
    if gmail_draft_id is not None:
        row.gmail_draft_id = gmail_draft_id
    if brief is not None:
        row.brief_json = dict(brief)
    session.flush()
    return row


def close(
    session: Session, outreach_id: int, *, now: datetime, cool_off_days: int = COOL_OFF_DAYS
) -> Outreach:
    """Close a row (a skip, a reply handled, or nothing more to do) and start its cool-off."""
    when = aware(now, "now")
    row = _get(session, outreach_id)
    if row.status in ENDED:
        raise OutreachError(f"outreach {outreach_id} is already {row.status}")
    row.status = CLOSED
    row.last_action_at = when
    row.cool_off_until = when + timedelta(days=cool_off_days)
    session.flush()
    return row


def closed_until(session: Session, company_id: int, as_of: datetime) -> datetime | None:
    """When the cool-off that I started (not one of an expired suggestion) ends; None when there is none."""
    return session.scalar(
        select(func.max(Outreach.cool_off_until)).where(
            Outreach.company_id == company_id,
            Outreach.status == CLOSED,
            Outreach.cool_off_until > aware(as_of, "as_of"),
        )
    )


def request_draft(session: Session, company_id: int, *, now: datetime) -> Outreach:
    """Queue a draft: on the open "suggested" row, or on a new one (a Hot signals company has none). My own
    request, so the cool-off of a suggestion that expired unanswered does not stop it; one I started does.
    Raises for a row past "suggested". Asked twice: unchanged."""
    when = aware(now, "now")
    row = open_outreach(session, company_id)
    if row is None:
        if closed_until(session, company_id, when) is not None:
            raise OutreachError(f"company {company_id} is in a cool-off")
        row = Outreach(company_id=company_id, status=SUGGESTED, last_action_at=when, created_at=when)
        session.add(row)
    elif row.status != SUGGESTED:
        raise OutreachError(f"outreach {row.id} is {row.status}: no new draft")
    if row.draft_requested_at is None:
        row.draft_requested_at = when
        row.last_action_at = when
    session.flush()
    return row


def end_with_cool_off(session: Session, company_id: int, *, now: datetime, days: int) -> datetime:
    """Skip or snooze: close the open row, or start the cool-off without one. Returns when it ends. After a
    contact it is never under COOL_OFF_DAYS, and a longer one already running stays."""
    when = aware(now, "now")
    running = closed_until(session, company_id, when)
    row = open_outreach(session, company_id)
    if row is not None:
        if row.status in CONTACTED:
            days = max(days, COOL_OFF_DAYS)
        close(session, row.id, now=when, cool_off_days=days)
    elif running is None or running < when + timedelta(days=days):
        session.add(
            Outreach(
                company_id=company_id,
                status=CLOSED,
                last_action_at=when,
                created_at=when,
                cool_off_until=when + timedelta(days=days),
            )
        )
        session.flush()
    until = closed_until(session, company_id, when)
    assert until is not None
    return until


def expire_stale(
    session: Session,
    *,
    now: datetime,
    after_days: int = EXPIRE_AFTER_DAYS,
    cool_off_days: int = EXPIRED_COOL_OFF_DAYS,
) -> list[int]:
    """Expire every "suggested" row (not one waiting for its draft) with no action for `after_days`:
    status "expired", a cool-off of `cool_off_days`. Returns the expired row ids, oldest first."""
    when = aware(now, "now")
    stmt = (
        select(Outreach)
        .where(
            Outreach.status == SUGGESTED,
            Outreach.draft_requested_at.is_(None),
            Outreach.last_action_at <= when - timedelta(days=after_days),
        )
        .order_by(Outreach.id)
    )
    rows = list(session.scalars(stmt))
    for row in rows:
        row.status = EXPIRED
        row.last_action_at = when
        row.cool_off_until = when + timedelta(days=cool_off_days)
    session.flush()
    return [row.id for row in rows]


def from_suggester() -> ColumnElement[bool]:
    """A row the suggester made: its score_json is a JSON object (not SQL NULL, not JSON null)."""
    return func.jsonb_typeof(Outreach.score_json) == "object"


def suggester_rows_since(session: Session, since: datetime) -> Sequence[Outreach]:
    """Rows the suggester created at or after `since` (they carry score_json), whatever their status
    now: a suggestion drafted, closed or expired the same day still counts. Oldest first."""
    when = aware(since, "since")
    stmt = select(Outreach).where(from_suggester(), Outreach.created_at >= when).order_by(Outreach.id)
    return session.scalars(stmt).all()


def drafts_since(session: Session, since: datetime) -> int:
    """Drafts made at or after `since`: first drafts AND follow-up drafts (each counts once), for
    the daily cap of 5. A row that was drafted and later followed up in the window counts twice."""
    when = aware(since, "since")
    first = func.count().filter(Outreach.drafted_at >= when)
    follow = func.count().filter(Outreach.followed_up_at >= when)
    stmt = select(first, follow).where(or_(Outreach.drafted_at >= when, Outreach.followed_up_at >= when))
    firsts, follow_ups = session.execute(stmt).one()
    return int(firsts) + int(follow_ups)


def history(session: Session, company_id: int) -> Sequence[Outreach]:
    """Every outreach row for a company, oldest first."""
    stmt = select(Outreach).where(Outreach.company_id == company_id).order_by(Outreach.id)
    return session.scalars(stmt).all()


def _get(session: Session, outreach_id: int) -> Outreach:
    row = session.get(Outreach, outreach_id)
    if row is None:
        raise OutreachError(f"no outreach {outreach_id}")
    return row
