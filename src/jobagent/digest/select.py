"""Which ranked jobs go into the digest, grouped into sections (HLD §8). Reads the DB, no I/O else.

A job qualifies when it is active, belongs to a confirmed Tier 1 or Tier 1 Startups company, is
ranked High or Medium against the CURRENT effective profile hash, and is in no digest that was sent
or may have been (runs with digest_status "sent", or "sending" until digest/send.reconcile settles it).
Sections:
- Tier 1 India (country IN) and Tier 1 Europe (a hub country; star for us_transfer_path); other
  Tier 1 locations are left out;
- Tier 1 Startups, Can apply: India or a Europe hub, or no country at all (bare "Remote" is tagged
  "Remote (unspecified)", anything else "Location unclear"); never Outreach only;
- Tier 1 Startups, Outreach only: every other location (US, Singapore, ...).
Startup lines also carry the visa label (pipeline/visa.py). Full lines show the pay: the board's own
pay text, else the structured yearly salary (e.g. GBP 90000-150000 shows as "£90K", en dash, "£150K").
Warnings (the YC directory or the YC job pages blocked 3 runs in a row) are shown above the sections.

The startup companies (digest/startups.py) sit around the startup jobs: Hot signals before them, Take
your shot after (HLD §8). Companies are numbered 1..N across both, for the reply commands; jobs are
never numbered, they carry a code that is the same in every email (J<job id>).

One email shows at most MAX_LINES job lines over all job sections: High first, then by score. At least
STARTUP_LINES of them are kept for startup jobs (when there are that many), so a Tier 1 backlog cannot
hold startups back. The rest wait: they are counted in one line, not marked as emailed, and compete again
in the next email.

Every job section follows one rule: all High jobs in full; the top MEDIUM_FULL Medium jobs in full;
every other Medium job as a compact row (score, company, title, city, link). Everything shown counts as
emailed once it is sent.

A job the AI could not rank (model "rule") is never shown on its own: it waits for a run that ranks it
(pipeline/rank, db/rank_warning). An identical posting of a ranked job still counts as that job.

Exact duplicates (same company, title, city and description hash) are one line: the best score,
"+N identical posting(s)", and every job id. Jobs without a description hash are never merged.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from jobagent.db import repo
from jobagent.db import yc_jobs as yc_store
from jobagent.db.digest_items import COMPANY
from jobagent.db.models import Company, Job, Ranking
from jobagent.pipeline import filter_config as cfg
from jobagent.pipeline.locations import parse_location
from jobagent.pipeline.rank import RULE_MODEL
from jobagent.pipeline.visa import visa_label

MEDIUM_FULL = 10
MAX_LINES = 40  # job lines in one email, all sections together
STARTUP_LINES = 10  # of those, kept for startup jobs; unused ones go to Tier 1
FITS = ("High", "Medium")
INDIA = "Tier 1 — India"
EUROPE = "Tier 1 — Europe"
STARTUP_CAN = "Tier 1 Startups — Can apply"
STARTUP_OUTREACH = "Tier 1 Startups — Outreach only"
SECTIONS = (INDIA, EUROPE, STARTUP_CAN, STARTUP_OUTREACH)  # the order in the email
TIER_1_SECTIONS = (INDIA, EUROPE)
HOT = "Hot signals"
SHOTS = "Take your shot"
T1 = "T1"
T1_STARTUP = "T1_STARTUP"
LOCATION_UNCLEAR = "Location unclear"
_SALARY_SYMBOLS = {"USD": "$", "GBP": "\u00a3", "EUR": "\u20ac", "INR": "\u20b9"}


@dataclass(frozen=True)
class DigestLine:
    job_ids: tuple[int, ...]  # every posting this line stands for (identical duplicates merged)
    score: int
    fit: str
    company: str
    title: str
    location: str
    yoe: str
    days_posted: int | None
    reason: str
    url: str  # from source data, never from the LLM
    star: bool = False  # Europe: the company has a US transfer path
    title_only: bool = False  # no description was available: ranked on title and location only
    visa: str | None = None  # startup lines only: the visa label
    pay: str | None = None  # the board's pay text, else the structured salary
    tag: str | None = None  # startup lines without a country: "Remote (unspecified)" / "Location unclear"

    @property
    def code(self) -> str:
        """The job's code in every email and reply ("applied J482"): its id, the lowest of a merged line."""
        return job_code(min(self.job_ids))

    @property
    def duplicates(self) -> int:
        return len(self.job_ids) - 1


@dataclass(frozen=True)
class Section:
    name: str
    full: list[DigestLine] = field(default_factory=list)
    compact: list[DigestLine] = field(default_factory=list)
    stars: bool = False  # show the star legend

    @property
    def count(self) -> int:
        return len(self.full) + len(self.compact)

    @property
    def lines(self) -> list[DigestLine]:
        return self.full + self.compact


def job_code(job_id: int) -> str:
    return f"J{job_id}"


@dataclass(frozen=True)
class RoleNews:
    """An open role behind a startup's signal: what I need to decide on it, and the posting."""

    news: str  # "New role 2 days ago" / "First engineering role today"
    title: str
    location: str
    visa: str
    code: str  # the job's code, as on job lines
    url: str | None  # from the job board; None: not a web link


@dataclass(frozen=True)
class CompanyLine:
    """A startup under Hot signals or Take your shot. The texts are untrusted (YC, LLM): escaped."""

    company_id: int
    name: str
    one_liner: str | None = None
    team_size: int | None = None
    yc_batch: str | None = None
    signal: str | None = None  # other than roles, in plain words: "team 12 to 17"
    news: tuple[RoleNews, ...] = ()  # the roles behind its signals, newest first
    more_news: int = 0  # further such roles, not listed
    why_you: str | None = None
    angle: str | None = None
    roles: int | None = None  # open roles that passed my filter; None: not shown (Hot signals)
    yc_url: str | None = None
    website: str | None = None

    @property
    def facts(self) -> str:
        """ "12 people · YC W26 · 2 matching roles"; a size of 0 (YC's blank) or unknown is left out."""
        parts = [_plural(self.team_size, "person", "people")] if self.team_size else []
        if self.yc_batch:
            parts.append(f"YC {self.yc_batch}")
        if self.roles is not None:
            parts.append(_plural(self.roles, "matching role", "matching roles"))
        return " · ".join(parts)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


@dataclass(frozen=True)
class ReplyLine:
    """What happened to one reply command (digest/replies.py). My own text and company names: escaped."""

    ok: bool
    text: str
    typed: str | None = None  # the line I wrote; None: the whole reply was refused
    closes: bool = False  # it closed a company (skip, snooze)
    email: str | None = None  # errors: the digest I replied to, "Sat 26 Dec morning email"


@dataclass(frozen=True)
class ReplyBlock:
    lines: tuple[ReplyLine, ...] = ()
    command_ids: tuple[int, ...] = ()  # the replies it reports, recorded before sending

    @property
    def title(self) -> str:
        """ "Your commands (2 applied, 1 not applied)"; a zero is left out."""
        applied = sum(1 for line in self.lines if line.ok)
        failed = len(self.lines) - applied
        counts = [f"{n} {name}" for n, name in ((applied, "applied"), (failed, "not applied")) if n]
        return f"Your commands ({', '.join(counts)})"

    @property
    def closes(self) -> bool:
        return any(line.closes for line in self.lines)

    @property
    def fixable(self) -> bool:
        """Whether an error names the email to answer again."""
        return any(line.email for line in self.lines)


@dataclass(frozen=True)
class Digest:
    sections: list[Section]
    subject: str
    today: date
    warnings: tuple[str, ...] = ()  # shown above the sections (counts and hosts only)
    hot: tuple[CompanyLine, ...] = ()
    shots: tuple[CompanyLine, ...] = ()
    footer: str | None = None  # private: the email only, never logged
    commands: bool = False  # show the reply-command hints
    replies: ReplyBlock = ReplyBlock()  # opens the email; alone it never makes one
    waiting: int = 0  # job lines left for the next emails (MAX_LINES)
    waiting_ids: frozenset[int] = frozenset()  # their job ids: not emailed, and not in Hot signals either
    board_ids: tuple[int, ...] = ()  # the sources a warning is about, recorded before sending
    rank_alert: bool = False  # the first warning is about AI ranking (db/rank_warning): recorded too
    notices: tuple[str, ...] = ()  # keys of the backup and storage warnings (db/backups): recorded too

    @property
    def waiting_text(self) -> str | None:
        if not self.waiting:
            return None
        if self.waiting == 1:
            return "1 more job is waiting for the next email"
        return f"{self.waiting} more jobs are waiting for the next emails"

    @property
    def numbered(self) -> tuple[tuple[int, CompanyLine], ...]:
        """Every company with its number in this email: Hot signals, then Take your shot."""
        return tuple(enumerate(self.hot + self.shots, 1))

    @property
    def items(self) -> list[tuple[int, str, int]]:
        """(number, kind, company id): what digest_item records before sending."""
        return [(n, COMPANY, line.company_id) for n, line in self.numbered]

    @property
    def blocks(self) -> list[tuple[str, Section | tuple[tuple[int, CompanyLine], ...]]]:
        """What the email shows, in order: ("jobs", section) or (HOT / SHOTS, numbered companies)."""
        hot, shots = self.numbered[: len(self.hot)], self.numbered[len(self.hot) :]
        out: list[tuple[str, Section | tuple[tuple[int, CompanyLine], ...]]] = []
        out += [("jobs", s) for s in self.sections if s.name in TIER_1_SECTIONS]
        out += [(HOT, hot)] if hot else []
        out += [("jobs", s) for s in self.sections if s.name not in TIER_1_SECTIONS]
        out += [(SHOTS, shots)] if shots else []
        return out

    @property
    def job_ids(self) -> frozenset[int]:
        """Everything rendered: the ids to record as emailed once the digest is sent."""
        return frozenset(i for s in self.sections for line in s.lines for i in line.job_ids)

    @property
    def count(self) -> int:
        return sum(s.count for s in self.sections)


@dataclass(frozen=True)
class DigestRow:
    job_id: int
    score: int
    fit: str
    reason: str
    model: str
    title: str
    company: str
    company_slug: str
    us_transfer_path: bool
    country: str | None
    city: str | None
    location_raw: str
    min_yoe: int | None
    max_yoe: int | None
    posted_at: datetime | None
    url: str
    description_hash: str | None
    title_only: bool = False  # no stored description (e.g. a job-alert email): ranked on title only
    tier: str = T1
    visa_label: str | None = None  # stored label; None on rows stored before it existed
    pay_text: str | None = None
    salary: tuple[int, int, str] | None = None  # (min, max, currency), yearly


def emailed_job_ids(session: Session) -> frozenset[int]:
    """Job ids already sent, or whose send is still unknown; a failed send's jobs go out again."""
    return repo.held_job_ids(session)


def select_digest(
    session: Session,
    effective_profile_hash: str,
    today: date,
    *,
    warnings: tuple[str, ...] = (),
    hot: Sequence[CompanyLine] = (),
    shots: Sequence[CompanyLine] = (),
    footer: str | None = None,
    commands: bool = False,
    replies: ReplyBlock = ReplyBlock(),
    board_ids: tuple[int, ...] = (),
    rank_alert: str | None = None,
    notices: tuple[str, ...] = (),
) -> Digest | None:
    """The next digest, or None when there is nothing new to send (no job, no company, no rank_alert)."""
    emailed = emailed_job_ids(session)
    rows = [r for r in _rows(session, effective_profile_hash) if r.job_id not in emailed]
    return build_digest(
        rows,
        today,
        warnings=(*yc_store.warnings(session), *warnings),
        hot=hot,
        shots=shots,
        footer=footer,
        commands=commands,
        replies=replies,
        board_ids=board_ids,
        rank_alert=rank_alert,
        notices=notices,
    )


def build_digest(
    rows: Iterable[DigestRow],
    today: date,
    warnings: tuple[str, ...] = (),
    *,
    hot: Sequence[CompanyLine] = (),
    shots: Sequence[CompanyLine] = (),
    footer: str | None = None,
    commands: bool = False,
    replies: ReplyBlock = ReplyBlock(),
    board_ids: tuple[int, ...] = (),
    rank_alert: str | None = None,
    notices: tuple[str, ...] = (),
) -> Digest | None:
    """Pure: qualified rows -> sections, merged and ordered; None when empty. The warning `rank_alert`
    comes first and makes an email on its own."""
    by_section: dict[str, list[DigestRow]] = {name: [] for name in SECTIONS}
    for row in rows:
        section = _section_of(row)
        # Low never goes out, whatever the caller passed; a rule score says nothing (see below)
        if section is not None and (row.fit in FITS or row.model == RULE_MODEL):
            by_section[section].append(row)
    lines = {
        name: [_line(group, today, stars=name == EUROPE) for group in _merge(items) if _ranked(group)]
        for name, items in by_section.items()
    }
    shown = _capped(lines)
    waiting = [line for name in SECTIONS for line in lines[name] if line not in shown[name]]
    sections = [_section(name, kept) for name, kept in shown.items() if kept]
    companies = len(hot) + len(shots)
    if not sections and not companies and rank_alert is None:
        return None
    subject = subject_for(sections, len(shots), len(hot))
    if rank_alert is not None:
        warnings = (rank_alert, *warnings)
        subject = subject or rank_alert.partition(":")[0]
    return Digest(
        sections,
        subject,
        today,
        warnings,
        tuple(hot),
        tuple(shots),
        footer,
        commands,
        replies,
        waiting=len(waiting),
        waiting_ids=frozenset(i for line in waiting for i in line.job_ids),
        board_ids=board_ids,
        rank_alert=rank_alert is not None,
        notices=notices,
    )


def subject_for(sections: Sequence[Section], shots: int = 0, hot: int = 0) -> str:
    """E.g. "9 new: 5 Tier 1, 4 Startup · 5 to reach out to · 3 startups with news" (lines after merging;
    zeros left out). Only Take your shot is "to reach out to"; Hot signals are news."""
    tier_1 = sum(s.count for s in sections if s.name in TIER_1_SECTIONS)
    startup = sum(s.count for s in sections if s.name not in TIER_1_SECTIONS)
    counts = [f"{n} {name}" for n, name in ((tier_1, "Tier 1"), (startup, "Startup")) if n]
    parts = [f"{tier_1 + startup} new: {', '.join(counts)}"] if counts else []
    if shots:
        parts.append(f"{shots} to reach out to")
    if hot:
        parts.append(_plural(hot, "startup with news", "startups with news"))
    return " · ".join(parts)


def yoe_text(min_yoe: int | None, max_yoe: int | None) -> str:
    if min_yoe is None:
        return "YOE n/a"
    if max_yoe is not None and max_yoe != min_yoe:
        return f"{min_yoe}\u2013{max_yoe} yrs"
    return f"{min_yoe}+ yrs"


def salary_text(salary: tuple[int, int, str] | None) -> str | None:
    """(90000, 150000, "GBP") -> "£90K" + en dash + "£150K".
    A currency without a symbol: "CAD 90K" + en dash + "150K"."""
    if salary is None:
        return None
    low, high, currency = salary
    symbol = _SALARY_SYMBOLS.get(currency)
    amount = _short_amount(low) if low == high else f"{_short_amount(low)}\u2013{_short_amount(high)}"
    if symbol is None:
        return f"{currency} {amount}"
    return symbol + amount.replace("\u2013", "\u2013" + symbol)


def _short_amount(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return str(value)


def days_since(posted_at: datetime | None, today: date) -> int | None:
    return None if posted_at is None else max((today - posted_at.date()).days, 0)


# --- internals -----------------------------------------------------------------------------------


def _rows(session: Session, effective_profile_hash: str) -> list[DigestRow]:
    stmt = (
        select(
            Job.id,
            Ranking.score,
            Ranking.fit,
            Ranking.reason,
            Ranking.model,
            Job.title,
            Company.name,
            Company.slug,
            Company.tier,
            Company.us_transfer_path,
            Job.country,
            Job.city,
            Job.location_raw,
            Job.min_yoe,
            Job.max_yoe,
            Job.posted_at,
            Job.url,
            Job.description_hash,
            Job.description_text,
            Job.visa_label,
            Job.pay_text,
            Job.salary_min,
            Job.salary_max,
            Job.salary_currency,
        )
        .join(Job, Job.id == Ranking.job_id)
        .join(Company, Company.id == Job.company_id)
        .where(
            Ranking.effective_profile_hash == effective_profile_hash,
            or_(Ranking.fit.in_(FITS), Ranking.model == RULE_MODEL),
            Job.status == repo.ACTIVE,
            Company.tier.in_((T1, T1_STARTUP)),
            Company.review_status == "confirmed",  # unreviewed: only in the Unreviewed section
        )
    )
    rows = []
    for r in session.execute(stmt):
        rows.append(
            DigestRow(
                job_id=r.id,
                score=r.score,
                fit=r.fit,
                reason=r.reason,
                model=r.model,
                title=r.title,
                company=r.name,
                company_slug=r.slug,
                us_transfer_path=r.us_transfer_path,
                country=r.country,
                city=r.city,
                location_raw=r.location_raw,
                min_yoe=r.min_yoe,
                max_yoe=r.max_yoe,
                posted_at=r.posted_at,
                url=r.url,
                # older rows have the text but no stored hash: hash the text
                description_hash=r.description_hash or repo.description_hash(r.description_text),
                title_only=not r.description_text,
                tier=r.tier,
                visa_label=r.visa_label or visa_now(r.location_raw, r.description_text),
                pay_text=r.pay_text,
                salary=_salary(r.salary_min, r.salary_max, r.salary_currency),
            )
        )
    return rows


def place_name(city: str | None, country: str | None, location_raw: str) -> str:
    return ", ".join(p for p in (city, country) if p) or location_raw[:60] or "Location n/a"


def visa_now(location_raw: str, description: str | None) -> str:
    """The label of a row stored before visa labels existed (Brick 25), from its stored text."""
    location = parse_location(location_raw)
    return visa_label(
        countries=location.countries,
        remote=location.remote,
        location_raw=location_raw,
        description=description or "",
    )


def _countries(row: DigestRow) -> tuple[str, ...]:
    return (row.country,) if row.country else tuple(parse_location(row.location_raw).countries)


def _section_of(row: DigestRow) -> str | None:
    countries = _countries(row)
    if row.tier == T1_STARTUP:
        if not countries or any(c in cfg.CAN_APPLY_COUNTRIES for c in countries):
            return STARTUP_CAN  # no country: bare "Remote" or an unreadable location, never outreach
        return STARTUP_OUTREACH
    if "IN" in countries:
        return INDIA
    if any(c in cfg.EUROPE_HUB_COUNTRIES for c in countries):
        return EUROPE
    return None


def _order(line: DigestLine) -> tuple[bool, int, int, str, int]:
    """High first, then the score, then newest."""
    return (line.fit != "High", -line.score, _age(line), line.title, min(line.job_ids))


def _capped(lines: dict[str, list[DigestLine]]) -> dict[str, list[DigestLine]]:
    """At most MAX_LINES lines over all sections, best first, each section in order. The best STARTUP_LINES
    startup lines are always among them."""
    ranked = sorted(
        ((name, line) for name, found in lines.items() for line in found), key=lambda item: _order(item[1])
    )
    kept = [item for item in ranked if item[0] not in TIER_1_SECTIONS][:STARTUP_LINES]
    kept += [item for item in ranked if item not in kept][: MAX_LINES - len(kept)]
    return {name: sorted((line for n, line in kept if n == name), key=_order) for name in lines}


def _section(name: str, lines: list[DigestLine]) -> Section:
    high = [line for line in lines if line.fit == "High"]
    medium = [line for line in lines if line.fit == "Medium"]
    return Section(
        name,
        full=high + medium[:MEDIUM_FULL],
        compact=medium[MEDIUM_FULL:],
        stars=any(line.star for line in lines),
    )


def _age(line: DigestLine) -> int:
    """Newer first among equal scores; unknown posting date last."""
    return line.days_posted if line.days_posted is not None else 10**6


def _merge(rows: list[DigestRow]) -> list[list[DigestRow]]:
    """Exact duplicates only: same company, title, city and description hash."""
    groups: dict[object, list[DigestRow]] = {}
    for row in rows:
        key: object = (
            (row.company_slug, row.title.casefold(), row.city, row.description_hash)
            if row.description_hash
            else ("job", row.job_id)
        )
        groups.setdefault(key, []).append(row)
    return list(groups.values())


def _ranked(group: list[DigestRow]) -> list[DigestRow]:
    """The postings the AI ranked."""
    return [r for r in group if r.model != RULE_MODEL]


def _line(group: list[DigestRow], today: date, *, stars: bool) -> DigestLine:
    best = max(_ranked(group), key=lambda r: (r.score, -(r.job_id)))
    location = place_name(best.city, best.country, best.location_raw)
    return DigestLine(
        job_ids=tuple(sorted(r.job_id for r in group)),
        score=best.score,
        fit=best.fit,
        company=best.company,
        title=best.title,
        location=location,
        yoe=yoe_text(best.min_yoe, best.max_yoe),
        days_posted=days_since(best.posted_at, today),
        reason=best.reason,
        url=best.url,
        star=stars and best.us_transfer_path,
        title_only=best.title_only,
        visa=best.visa_label if best.tier == T1_STARTUP else None,
        tag=_tag(best),
        pay=best.pay_text or salary_text(best.salary),
    )


def _salary(low: int | None, high: int | None, currency: str | None) -> tuple[int, int, str] | None:
    return (low, high, currency) if low is not None and high is not None and currency else None


def _tag(row: DigestRow) -> str | None:
    """Startup rows without a country say why they are under Can apply anyway."""
    if row.tier != T1_STARTUP or _countries(row):
        return None
    return cfg.REMOTE_UNSPECIFIED_LABEL if parse_location(row.location_raw).remote else LOCATION_UNCLEAR
