"""The startups worth a cold email today: Take your shot and Hot signals (HLD §8). Reads the DB only.

- Take your shot: the suggestions made today (IST) that are still "suggested" and that no digest has
  shown: so only the first digest sent that day, or the next one when that send failed. Only when
  SUGGEST_ENABLED is on. At most SHOTS_MAX, best score first.
- Hot signals: confirmed Tier 1 Startups with a signal from the last HOT_DAYS days that no digest has
  shown, newest first, at most HOT_MAX. A company whose only news is new_batch comes after all the
  others, at most BATCH_MAX per email: a whole batch starts on the same day. The most useful first
  (_by_openings, then _batch_order), and none whose every opening says "No sponsorship". Not a company already
  under Take your shot in this email, nor one cooling off because I closed it, nor one whose every
  opening says "No sponsorship" (pipeline/suggest.clear_no, the suggester's rule).

A role signal counts only while the role is open: its job, or the board job it was merged into, is
active, and passes my normal job filter (pipeline/filter), first engineering posts included: a role I
cannot take is no news. Nor is a role the email lists as a job, now (`in_email`) or before
(repo.held_job_ids), nor one ranked Low for the current profile, nor one still waiting for the AI to rank
it (its news comes after that); a role never tried stays. A company
left without news is not shown, so it is not recorded as shown either. A later role that fits has its
own new_role signal (pipeline/signals).

Shown is read from digest_item (db/digest_items.companies_shown), so there is nothing else to record: a
company line prints all of the company's unshown signals (at most ROLES_MAX roles, then "+N more"), in
whichever section it is, and they are shown once that email is sent. Over the cap, a company waits for
the next digest.

one_liner, why_you, angle and job titles are untrusted text: the templates escape them; links are
http(s) only. Nothing here logs: StartupLines.held is counts only.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote, urlparse

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, aliased

from jobagent.core.clock import aware
from jobagent.core.models import Tier
from jobagent.db import digest_items, outreach, repo, signals
from jobagent.db import suggest as store
from jobagent.db.models import Company, Job, Ranking, Signal
from jobagent.db.suggest import CachedFit, OpenJob
from jobagent.digest.render import days_text
from jobagent.digest.select import CompanyLine, RoleNews, job_code, place_name, visa_now
from jobagent.pipeline.filter import startup_job_passes
from jobagent.pipeline.rank import RULE_MODEL
from jobagent.pipeline.suggest import IST, clear_no, day_start, matching_roles, open_region
from jobagent.pipeline.visa import INDIA_BASED, NO_SPONSORSHIP, REMOTE_OK

HOT_DAYS = 7
HOT_MAX = 5
BATCH_MAX = 2  # of the HOT_MAX, companies whose only news is their new batch
SHOTS_MAX = 5
TEXT_MAX = 240  # one_liner, why_you, angle: a runaway text must not fill the email
TITLE_MAX = 70
ROLES_MAX = 3  # roles listed per company
YC_PAGE = "https://www.ycombinator.com/companies/"
ROLE_KINDS = (signals.FIRST_ENG_POST, signals.NEW_ROLE)


@dataclass(frozen=True)
class FreshSignal:
    kind: str
    occurred_at: datetime
    detail: str | None
    role: Job | None = None  # the open job behind a role signal (the board job of a merged pair)


@dataclass(frozen=True)
class Held:
    """What Hot signals left out. Counts only."""

    waiting: int = 0  # companies over the cap: the next digest
    new_batch: int = 0  # companies with only a new batch, over their cap: later, if still within HOT_DAYS
    cooling_off: int = 0  # companies I closed
    no_sponsorship: int = 0  # companies whose every opening says so
    closed_roles: int = 0  # signals whose role is no longer open
    already_sent: int = 0  # signals of roles already emailed as a job
    in_this_email: int = 0  # signals of roles in the job sections of the same email
    not_ranked: int = 0  # signals of roles waiting for the AI to rank them
    ranked_low: int = 0  # signals of roles ranked Low for the current profile
    not_matching: int = 0  # signals of roles that fail my job filter


@dataclass(frozen=True)
class StartupLines:
    hot: tuple[CompanyLine, ...] = ()
    shots: tuple[CompanyLine, ...] = ()
    held: Held = Held()

    def summary(self) -> str | None:
        """Counts only, for the run summary; None when there was nothing."""
        h = self.held
        if not (self.hot or self.shots or h != Held()):
            return None
        return (
            f"startups: {len(self.shots)} take your shot, {len(self.hot)} hot signals ({h.waiting} waiting, "
            f"{h.new_batch} new batch waiting; left out: {h.cooling_off} cooling off, "
            f"{h.no_sponsorship} no sponsorship; role signals left out: {h.not_matching} not matching the "
            f"filter, {h.in_this_email} in this email's jobs, "
            f"{h.already_sent} already emailed, {h.not_ranked} not ranked yet, {h.ranked_low} ranked Low, "
            f"{h.closed_roles} closed)"
        )


def startup_lines(
    session: Session,
    *,
    now: datetime,
    effective_hash: str,
    suggest_enabled: bool,
    in_email: AbstractSet[int],
) -> StartupLines:
    """`in_email`: the ids of the jobs in the job sections of the email being built."""
    now = aware(now, "now")
    shown = digest_items.companies_shown(session)
    fresh, dropped = _fresh_signals(session, now, shown, effective_hash, in_email)
    shots = _shots(session, now, shown, fresh) if suggest_enabled else ()

    taken = {line.company_id for line in shots}
    cooling = outreach.closed_cooling_off(session, now)
    companies = _companies(session, fresh)
    jobs = store.open_jobs(session, fresh)
    refused = {c for c in fresh if clear_no(jobs.get(c, []), companies[c].regions)}
    batch_only = {c for c, found in fresh.items() if _only_new_batch(found)}
    refused |= {c for c in batch_only if _all_say_no(jobs.get(c, []))}
    hot_ids = [c for c in fresh if c not in taken | cooling | refused]
    hot_ids.sort(key=lambda c: (-_newest(fresh[c]).timestamp(), c))
    news = [c for c in hot_ids if c not in batch_only]
    batch = [c for c in hot_ids if c in batch_only]
    fits = {c: f.fit for c, f in _current_fits(session, batch, effective_hash).items()}
    suitable, unsuitable = _by_openings(session, batch, effective_hash)
    batch.sort(
        key=lambda c: (
            c in unsuitable,
            c not in suitable,
            *_batch_order(companies[c], jobs.get(c, []), fits.get(c)),
        )
    )
    chosen = news[:HOT_MAX]
    batch_places = min(BATCH_MAX, HOT_MAX - len(chosen))
    chosen += batch[:batch_places]
    why = {c: fit.why_you for c, fit in _current_fits(session, chosen, effective_hash).items()}
    hot = [_line(companies[c], fresh[c], now, why_you=why.get(c)) for c in chosen]
    held = Held(
        waiting=len(news[HOT_MAX:]),
        new_batch=len(batch[batch_places:]),
        cooling_off=len(cooling & fresh.keys()),
        no_sponsorship=len(refused - cooling - taken),
        closed_roles=dropped["closed"],
        not_matching=dropped["not_matching"],
        already_sent=dropped["already_sent"],
        in_this_email=dropped["in_this_email"],
        not_ranked=dropped["not_ranked"],
        ranked_low=dropped["ranked_low"],
    )
    return StartupLines(tuple(hot), tuple(shots), held)


def signal_text(found: Sequence[FreshSignal]) -> str | None:
    """The signals that are not about a role, in plain words."""
    parts: list[str] = []
    for s in sorted(found, key=lambda s: s.occurred_at, reverse=True):
        if s.kind == signals.TEAM_GROWTH:
            parts.append(f"team {s.detail.replace(' -> ', ' to ')}" if s.detail else "team is growing")
        elif s.kind == signals.NEW_BATCH:
            parts.append(f"in the new YC {s.detail} batch" if s.detail else "in the new YC batch")
        elif s.kind not in ROLE_KINDS:
            parts.append(f"{s.kind}: {_clean(s.detail, TITLE_MAX) or 'no detail'}")
    return "; ".join(parts) or None


def role_news(found: Sequence[FreshSignal], now: datetime) -> tuple[RoleNews, ...]:
    """Every role behind the signals, newest first. One job is one role, however many signals it gave."""
    first = {s.role.id for s in found if s.role is not None and s.kind == signals.FIRST_ENG_POST}
    out: dict[int, RoleNews] = {}
    for s in sorted(found, key=lambda s: s.occurred_at, reverse=True):
        job = s.role
        if job is None or job.id in out:
            continue
        kind = "First engineering role" if job.id in first else "New role"
        out[job.id] = RoleNews(
            news=f"{kind} {_days_ago(s.occurred_at, now)}",
            title=_clean(job.title, TITLE_MAX) or "Untitled role",
            location=place_name(job.city, job.country, job.location_raw),
            visa=job.visa_label or visa_now(job.location_raw, job.description_text),
            code=job_code(job.id),
            url=web_url(job.url),
        )
    return tuple(out.values())


def web_url(value: str | None) -> str | None:
    """The link, only when it is http(s) with a host."""
    url = (value or "").strip()
    try:
        parsed = urlparse(url)
    except ValueError:  # e.g. "https://[x"
        return None
    return url if parsed.scheme in ("http", "https") and parsed.netloc else None


# --- internals -----------------------------------------------------------------------------------


def _fresh_signals(
    session: Session,
    now: datetime,
    shown: dict[int, datetime],
    effective_hash: str,
    in_email: AbstractSet[int],
) -> tuple[dict[int, list[FreshSignal]], Counter[str]]:
    """company id -> its recent signals no digest has shown; and how many role signals were left out."""
    board = aliased(Job)
    stmt = (
        select(Signal, Job, board)
        .join(Company, Company.id == Signal.company_id)
        .outerjoin(
            Job,
            and_(
                Signal.kind.in_(ROLE_KINDS),
                Job.company_id == Signal.company_id,
                Job.source_job_id == Signal.dedupe_key,
            ),
        )
        .outerjoin(board, board.id == Job.merged_into_id)
        .where(
            Signal.occurred_at >= now - timedelta(days=HOT_DAYS),
            Company.tier == Tier.T1_STARTUP.value,
            Company.review_status == repo.CONFIRMED,
        )
        .order_by(Signal.occurred_at.desc(), Signal.id.desc())
    )
    fresh: dict[int, list[FreshSignal]] = defaultdict(list)
    dropped: Counter[str] = Counter()
    emailed = repo.held_job_ids(session)
    low = _ranked_low(session, effective_hash)
    waiting = _not_ranked(session, effective_hash)
    for signal, job, board_job in session.execute(stmt):
        shown_at = shown.get(signal.company_id)
        if shown_at is not None and signal.created_at <= shown_at:
            continue
        role = None
        if signal.kind in ROLE_KINDS:
            role = next((j for j in (board_job, job) if j is not None and j.status == repo.ACTIVE), None)
            if role is None:
                dropped["closed"] += 1
                continue
            reason = _left_out(role, in_email=in_email, emailed=emailed, waiting=waiting, low=low)
            if reason is not None:
                dropped[reason] += 1
                continue
        fresh[signal.company_id].append(FreshSignal(signal.kind, signal.occurred_at, signal.detail, role))
    return dict(fresh), dropped


def _left_out(
    job: Job,
    *,
    in_email: AbstractSet[int],
    emailed: AbstractSet[int],
    waiting: AbstractSet[int],
    low: AbstractSet[int],
) -> str | None:
    """Why an open role is no news (a Held field name), or None."""
    if not _passes_filter(job):
        return "not_matching"
    if job.id in in_email:
        return "in_this_email"
    if job.id in emailed:
        return "already_sent"
    if job.id in waiting:
        return "not_ranked"
    return "ranked_low" if job.id in low else None


def _ranked_low(session: Session, effective_hash: str) -> frozenset[int]:
    """Active jobs ranked Low for the current profile (a ranking for an older profile does not count)."""
    stmt = (
        select(Ranking.job_id)
        .join(Job, Job.id == Ranking.job_id)
        .where(
            Ranking.effective_profile_hash == effective_hash,
            Ranking.fit == "Low",
            Ranking.model != RULE_MODEL,
            Job.status == repo.ACTIVE,
        )
    )
    return frozenset(session.scalars(stmt))


def _not_ranked(session: Session, effective_hash: str) -> frozenset[int]:
    """Jobs with only the rule score: the AI could not rank them yet."""
    stmt = select(Ranking.job_id).where(
        Ranking.effective_profile_hash == effective_hash, Ranking.model == RULE_MODEL
    )
    return frozenset(session.scalars(stmt))


def _passes_filter(job: Job) -> bool:
    passed, _ = startup_job_passes(
        title=job.title, location_raw=job.location_raw, min_yoe=job.min_yoe, max_yoe=job.max_yoe
    )
    return passed


def _shots(
    session: Session, now: datetime, shown: dict[int, datetime], fresh: dict[int, list[FreshSignal]]
) -> tuple[CompanyLine, ...]:
    rows = [
        row
        for row in outreach.suggester_rows_since(session, day_start(now))
        if row.status == outreach.SUGGESTED
        and not digest_items.suggestion_shown(shown, row.company_id, row.created_at)
    ]
    companies = _companies(session, [row.company_id for row in rows])
    rows = [row for row in rows if row.company_id in companies]
    rows.sort(key=lambda row: (-float((row.score_json or {}).get("final", 0)), row.id))
    rows = rows[:SHOTS_MAX]
    jobs = store.open_jobs(session, [row.company_id for row in rows])
    return tuple(
        _line(
            companies[row.company_id],
            fresh.get(row.company_id, []),
            now,
            why_you=(row.score_json or {}).get("why_you"),
            angle=(row.score_json or {}).get("angle"),
            roles=len(matching_roles(jobs.get(row.company_id, []))),
        )
        for row in rows
    )


def _companies(session: Session, ids: Iterable[int]) -> dict[int, Company]:
    """Confirmed Tier 1 Startups only: a tier I changed since takes the company out."""
    stmt = select(Company).where(
        Company.id.in_(list(ids)),
        Company.tier == Tier.T1_STARTUP.value,
        Company.review_status == repo.CONFIRMED,
    )
    return {c.id: c for c in session.scalars(stmt)}


def _line(
    company: Company,
    found: Sequence[FreshSignal],
    now: datetime,
    *,
    why_you: str | None = None,
    angle: str | None = None,
    roles: int | None = None,
) -> CompanyLine:
    roles_news = role_news(found, now)
    from_yc = company.source_list == "yc" or company.yc_batch is not None
    return CompanyLine(
        company_id=company.id,
        name=company.name,
        one_liner=_clean(company.one_liner, TEXT_MAX),
        team_size=company.team_size,
        yc_batch=company.yc_batch,
        signal=signal_text(found),
        news=roles_news[:ROLES_MAX],
        more_news=max(len(roles_news) - ROLES_MAX, 0),
        why_you=_clean(why_you, TEXT_MAX),
        angle=_clean(angle, TEXT_MAX),
        roles=roles,
        yc_url=YC_PAGE + quote(company.slug, safe="") if from_yc else None,
        website=web_url(company.website),
    )


def _only_new_batch(found: Sequence[FreshSignal]) -> bool:
    return all(s.kind == signals.NEW_BATCH for s in found)


def _all_say_no(jobs: Sequence[OpenJob]) -> bool:
    """Stricter than clear_no: a place or region open to me does not save a new-batch company."""
    return bool(jobs) and all(j.visa_label == NO_SPONSORSHIP for j in jobs)


def _batch_order(company: Company, jobs: Sequence[OpenJob], fit: int | None) -> tuple[bool, bool, int, int]:
    """After the openings (_by_openings): hiring (YC's flag), India or remote (YC's regions or a job's
    label), the best cached fit (none: last), then id."""
    open_to_me = open_region(company.regions or ()) or any(
        j.visa_label in (INDIA_BASED, REMOTE_OK) for j in jobs
    )
    return company.is_hiring is not True, not open_to_me, -fit if fit is not None else 1, company.id


def _by_openings(session: Session, ids: Sequence[int], effective_hash: str) -> tuple[set[int], set[int]]:
    """(companies with a suitable role, companies whose every opening fails my filter). Suitable: passes
    my filter and is not ranked Low for the current profile. The first group goes first and the second
    last; a company with no known opening, or whose only fitting roles are ranked Low, is in neither."""
    stmt = select(Job).where(Job.company_id.in_(ids), Job.status == repo.ACTIVE, Job.merged_into_id.is_(None))
    low = _ranked_low(session, effective_hash)
    known: set[int] = set()
    passing: set[int] = set()
    suitable: set[int] = set()
    for job in session.scalars(stmt):
        known.add(job.company_id)
        if _passes_filter(job):
            passing.add(job.company_id)
            if job.id not in low:
                suitable.add(job.company_id)
    return suitable, known - passing


def _current_fits(session: Session, ids: Sequence[int], effective_hash: str) -> dict[int, CachedFit]:
    """Cached fits made for the current profile."""
    cached = store.cached_fits(session, ids)
    return {c: fit for c, fit in cached.items() if fit.effective_profile_hash == effective_hash}


def _newest(found: Sequence[FreshSignal]) -> datetime:
    return max(s.occurred_at for s in found)


def _days_ago(when: datetime, now: datetime) -> str:
    return days_text(max((now.astimezone(IST).date() - when.astimezone(IST).date()).days, 0))


def _clean(text: str | None, limit: int) -> str | None:
    """One line, cut at `limit` characters; None when empty."""
    line = " ".join((text or "").split())
    return (line if len(line) <= limit else line[: limit - 1].rstrip() + "…") or None
