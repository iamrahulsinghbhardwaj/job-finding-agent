"""Hot signals and Take your shot against the test database, over several runs, with a fake Gmail.

One test is one transaction, so the database's now() never moves: send() moves each run's attempt time
itself, and signals and suggestions get explicit creation times.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from jobagent.core.settings import Settings
from jobagent.core.timing import StepTimer
from jobagent.db import digest_items, outreach, repo, run_times, signals
from jobagent.db import suggest as store
from jobagent.db.models import Company, DigestItem, IngestRun, Job, Run, Signal, Source
from jobagent.db.suggest import CachedFit
from jobagent.digest.startups import StartupLines, startup_lines
from jobagent.jobs import run as run_module
from jobagent.jobs.run import digest_step
from jobagent.pipeline.signals import detect
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import startup
from tests.db.test_digest_send import PROFILE, add_jobs, status
from tests.db.test_digest_send import settings as settings
from tests.db.test_digest_store import HASH, rank
from tests.mail_fakes import FakeMailer

pytestmark = needs_db

MORNING = datetime(2026, 12, 1, 1, 20, tzinfo=UTC)  # 06:50 IST
EVENING = MORNING + timedelta(hours=11)
NEXT_DAY = MORNING + timedelta(days=1)
HOUR = timedelta(hours=1)


def grow(session: Session, company_id: int, at: datetime, size: int = 17) -> None:
    """A team_growth signal that happened, and was stored, at `at`."""
    signals.add_signal(
        session,
        company_id=company_id,
        kind=signals.TEAM_GROWTH,
        occurred_at=at,
        detail=f"12 -> {size}",
        new_size=size,
    )
    session.execute(
        update(Signal)
        .where(Signal.company_id == company_id, Signal.dedupe_key == f"to:{size}")
        .values(created_at=at)
    )


def open_role(
    session: Session,
    company_id: int,
    at: datetime,
    job_id: str = "j1",
    *,
    yc: bool = False,
    title: str = "Backend Engineer",
    visa: str | None = "Unknown",
    min_yoe: int | None = None,
    first: bool = False,
) -> int:
    """An active job on its own source, with its new_role signal (and first_eng_post); returns
    the job's id."""
    source = Source(
        company_id=company_id,
        kind="yc" if yc else "platform",
        platform="yc" if yc else "ashby",
        tenant=job_id,
    )
    session.add(source)
    session.flush()
    job = Job(
        company_id=company_id,
        source_id=source.id,
        source_job_id=job_id,
        title=title,
        location_raw="Remote",
        visa_label=visa,
        min_yoe=min_yoe,
        url="https://example.com/j",
        status="active",
    )
    session.add(job)
    session.flush()
    for kind in (signals.NEW_ROLE, signals.FIRST_ENG_POST) if first else (signals.NEW_ROLE,):
        signals.add_signal(
            session, company_id=company_id, kind=kind, occurred_at=at, detail=title, job_id=job_id
        )
    session.execute(update(Signal).where(Signal.dedupe_key == job_id).values(created_at=at))
    return job.id


def suggested(session: Session, slug: str, at: datetime, final: float = 80.0) -> int:
    company_id = startup(session, slug)
    score = {"final": final, "why_you": f"Why {slug}.", "angle": f"Angle {slug}."}
    outreach.suggest(session, company_id, now=at, score=score)
    return company_id


def lines(
    session: Session, now: datetime, *, on: bool = True, in_email: frozenset[int] = frozenset()
) -> StartupLines:
    return startup_lines(session, now=now, effective_hash=HASH, suggest_enabled=on, in_email=in_email)


def send(session: Session, at: datetime, *, ok: bool = True, on: bool = True) -> StartupLines:
    """What a run at `at` would show, recorded as sent (or failed)."""
    found = lines(session, at, on=on)
    run_id = repo.start_run(session)
    repo.begin_digest(session, run_id, [], f"<{run_id}@test>")
    companies = [line.company_id for line in found.hot + found.shots]
    digest_items.record_items(session, run_id, [(n, "company", c) for n, c in enumerate(companies, 1)])
    state = repo.DIGEST_SENT if ok else repo.DIGEST_FAILED
    session.execute(update(Run).where(Run.id == run_id).values(digest_status=state, digest_attempted_at=at))
    return found


def ids(found: tuple) -> list[int]:
    return [line.company_id for line in found]


# --- Take your shot -------------------------------------------------------------------------------


def test_suggestions_go_out_in_the_first_digest_of_the_day_only(session: Session) -> None:
    low, high = suggested(session, "low", MORNING, 60), suggested(session, "high", MORNING, 90)
    first = send(session, MORNING)
    assert ids(first.shots) == [high, low]  # best score first
    assert first.shots[0].why_you == "Why high."
    assert first.shots[0].angle == "Angle high."
    assert send(session, EVENING).shots == ()


def test_a_failed_morning_send_moves_them_to_the_evening(session: Session) -> None:
    company = suggested(session, "acme", MORNING)
    assert ids(send(session, MORNING, ok=False).shots) == [company]
    assert ids(send(session, EVENING).shots) == [company]
    assert lines(session, EVENING + HOUR).shots == ()


def test_suggestions_first_made_in_the_evening_are_not_lost(session: Session) -> None:
    send(session, MORNING)  # the suggester failed this morning
    company = suggested(session, "acme", EVENING)
    assert ids(send(session, EVENING).shots) == [company]


def test_off_means_absent_even_with_suggestions(session: Session) -> None:
    suggested(session, "acme", MORNING)
    assert lines(session, MORNING, on=False).shots == ()


def test_only_todays_untouched_suggestions(session: Session) -> None:
    suggested(session, "yesterday", MORNING - timedelta(days=1))
    drafted = suggested(session, "drafted", MORNING)
    [row] = outreach.history(session, drafted)
    outreach.advance(session, row.id, outreach.DRAFTED, now=MORNING)
    kept = suggested(session, "kept", MORNING)
    assert ids(lines(session, MORNING).shots) == [kept]


def test_matching_roles_are_counted(session: Session) -> None:
    company = suggested(session, "acme", MORNING)
    job_id = open_role(session, company, MORNING)
    open_role(session, company, MORNING, "unranked")
    ranking = {"job_id": job_id, "profile_version": 1, "effective_profile_hash": HASH, "model": "m"}
    ml = open_role(session, company, MORNING, "ml", title="Machine Learning Engineer")  # ranked, not wanted
    rows = [{**ranking, "job_id": i, "score": 80, "fit": "High", "reason": "r"} for i in (job_id, ml)]
    repo.upsert_rankings(session, rows)
    assert lines(session, MORNING).shots[0].roles == 1


@pytest.mark.parametrize(("minutes", "shown"), [(1, True), (7, False)])
def test_only_clock_skew_is_tolerated(session: Session, minutes: int, shown: bool) -> None:
    company = startup(session, "acme")
    grow(session, company, MORNING)
    assert ids(send(session, MORNING).hot) == [company]
    made = MORNING + timedelta(minutes=minutes)
    outreach.suggest(session, company, now=made, score={"final": 1.0})
    assert (lines(session, made).shots == ()) is shown


# --- Hot signals ------------------------------------------------------------------------------------


def test_a_signal_is_shown_once_and_a_new_one_shows_again(session: Session) -> None:
    company = startup(session, "acme")
    grow(session, company, MORNING - HOUR)
    assert send(session, MORNING).hot[0].signal == "team 12 to 17"
    assert send(session, EVENING).hot == ()
    grow(session, company, NEXT_DAY - HOUR, 25)
    assert send(session, NEXT_DAY).hot[0].signal == "team 12 to 25"  # only what is new


def test_a_failed_send_shows_the_signal_again(session: Session) -> None:
    company = startup(session, "acme")
    grow(session, company, MORNING - HOUR)
    send(session, MORNING, ok=False)
    assert ids(send(session, EVENING).hot) == [company]


def test_newest_first_five_at_a_time_and_nobody_is_lost(session: Session) -> None:
    companies = [startup(session, f"co{i}") for i in range(13)]
    for i, company in enumerate(companies):
        grow(session, company, MORNING - i * HOUR)
    first = send(session, MORNING)
    assert ids(first.hot) == companies[:5]
    assert first.held.waiting == 8
    assert ids(send(session, EVENING).hot) == companies[5:10]
    assert ids(send(session, NEXT_DAY).hot) == companies[10:]


NEW_YEAR = datetime(2027, 1, 1, 1, 20, tzinfo=UTC)


def batch_companies(session: Session, batch: str, n: int) -> list[int]:
    found = [startup(session, f"{batch.lower()}-{i}") for i in range(n)]
    session.execute(update(Company).where(Company.id.in_(found)).values(yc_batch=batch))
    return found


def detect_at(session: Session, at: datetime) -> None:
    """The run's detection, its new signals stored at `at` (created_at is the real clock otherwise)."""
    before = set(session.scalars(select(Signal.id)))
    detect(session, at)
    session.execute(update(Signal).where(Signal.id.not_in(before)).values(created_at=at))


def test_a_new_batch_comes_last_two_companies_per_email(session: Session) -> None:
    """Today's data shape: 31 December, then the two emails of 1 January."""
    w27 = batch_companies(session, "W27", 5)
    for batch in ("S26", "F26", "X27", "S27"):
        batch_companies(session, batch, 2)
    eve = NEW_YEAR - timedelta(hours=13)
    detect_at(session, eve)
    assert send(session, eve).hot == ()  # S26 and F26 are old news, W27 has not started

    grown, hiring = startup(session, "grown"), startup(session, "hiring")
    grow(session, grown, NEW_YEAR - timedelta(days=5))  # older than the batch's start, still first
    open_role(session, hiring, NEW_YEAR - timedelta(days=3))
    detect_at(session, NEW_YEAR)
    morning = send(session, NEW_YEAR)
    assert ids(morning.hot) == [hiring, grown, *w27[:2]]
    assert morning.hot[2].signal == "in the new YC W27 batch"
    assert (morning.held.waiting, morning.held.new_batch) == (0, 3)
    assert "0 waiting, 3 new batch waiting" in (morning.summary() or "")

    evening = NEW_YEAR + timedelta(hours=11)
    detect_at(session, evening)
    assert ids(send(session, evening).hot) == w27[2:4]


@pytest.mark.parametrize(("others", "places"), [(3, 2), (4, 1), (5, 0), (6, 0)])
def test_a_new_batch_only_takes_places_left_over(session: Session, others: int, places: int) -> None:
    w27 = batch_companies(session, "W27", 3)
    grown = [startup(session, f"co{i}") for i in range(others)]
    for i, company in enumerate(grown):
        grow(session, company, NEW_YEAR - timedelta(days=1) - i * HOUR)
    detect_at(session, NEW_YEAR)
    found = lines(session, NEW_YEAR)
    assert ids(found.hot) == grown[:5] + w27[:places]
    assert (found.held.waiting, found.held.new_batch) == (max(others - 5, 0), 3 - places)


def test_a_new_batch_company_counts_as_role_news_only_with_a_role_i_can_take(session: Session) -> None:
    fits, senior, *rest = batch_companies(session, "W27", 4)
    open_role(session, fits, NEW_YEAR - HOUR, "fits")
    open_role(session, senior, NEW_YEAR - HOUR, "senior", min_yoe=8)
    detect_at(session, NEW_YEAR)
    found = lines(session, NEW_YEAR)
    assert ids(found.hot) == [fits, *rest]  # one with role news, then two for the batch
    assert found.held.new_batch == 1  # senior: no role news, and last in the batch
    assert (found.hot[0].signal, len(found.hot[0].news)) == ("in the new YC W27 batch", 1)
    later = send(session, NEW_YEAR), send(session, NEW_YEAR + 12 * HOUR)
    assert [(line.company_id, line.news) for line in later[1].hot] == [(senior, ())]


def test_new_batch_companies_come_most_useful_first(session: Session) -> None:
    """Each step of the order beats all the later ones; ids run the other way, so id alone would fail."""
    interns, plain, low_fit, high_fit, old_fit, remote, hiring, role = batch_companies(session, "W27", 8)
    for company, score, profile_hash in (
        (low_fit, 40, HASH),
        (high_fit, 90, HASH),
        (old_fit, 99, "x" * 64),  # another profile's fit says nothing
        (interns, 95, HASH),
    ):
        fit = CachedFit(company, profile_hash, "m", score, "Why.", "Angle.", 0, NEW_YEAR)
        store.save_fits(session, [fit])
    session.execute(
        update(Company).where(Company.id.in_([remote, interns])).values(regions=["Partly Remote"])
    )
    session.execute(update(Company).where(Company.id.in_([hiring, interns])).values(is_hiring=True))
    # signals older than 7 days: these jobs are no role news, they only order
    past = NEW_YEAR - timedelta(days=9)
    rank(session, open_role(session, role, past, "role", title="Founding Engineer"), 60, "Medium")
    open_role(session, interns, past, "intern", title="Engineering Intern")  # every opening fails the filter
    open_role(session, interns, past, "sales", title="Account Executive")
    detect_at(session, NEW_YEAR)

    order: list[int] = []
    for i in range(4):
        order += ids(send(session, NEW_YEAR + i * 12 * HOUR).hot)
    assert order == [role, hiring, remote, high_fit, low_fit, plain, old_fit, interns]


@pytest.mark.parametrize(
    ("fit", "profile_hash", "suitable"),
    [("Low", HASH, False), ("Medium", HASH, True), ("Low", "x" * 64, True), (None, HASH, True)],
)
def test_a_role_ranked_low_is_not_a_suitable_role(
    session: Session, fit: str | None, profile_hash: str, suitable: bool
) -> None:
    """Not suitable, but it passes the filter: the company is ordered as one without known openings."""
    interns, hiring, role, later = batch_companies(session, "W27", 4)
    past = NEW_YEAR - timedelta(days=9)
    open_role(session, interns, past, "intern", title="Engineering Intern")
    session.execute(update(Company).where(Company.id == hiring).values(is_hiring=True))
    job_id = open_role(session, role, past, "role", title="Founding Engineer")
    if fit is not None:
        rank(session, job_id, 35, fit, profile_hash)
    detect_at(session, NEW_YEAR)
    order = ids(send(session, NEW_YEAR).hot) + ids(send(session, NEW_YEAR + 12 * HOUR).hot)
    assert order == ([role, hiring] if suitable else [hiring, role]) + [later, interns]


def test_one_passing_role_among_interns_keeps_a_company_out_of_last_place(session: Session) -> None:
    interns, mixed = batch_companies(session, "W27", 2)
    past = NEW_YEAR - timedelta(days=9)
    open_role(session, interns, past, "i1", title="Engineering Intern")
    open_role(session, mixed, past, "i2", title="Engineering Intern")
    rank(session, open_role(session, mixed, past, "low", title="Founding Engineer"), 35, "Low")
    detect_at(session, NEW_YEAR)
    assert ids(lines(session, NEW_YEAR).hot) == [mixed, interns]


def test_an_india_company_ranks_as_open_and_a_closed_role_does_not_count(session: Session) -> None:
    closed, india = batch_companies(session, "W27", 2)
    job = open_role(session, closed, NEW_YEAR - timedelta(days=9), title="Founding Engineer")
    session.execute(update(Job).where(Job.id == job).values(status="stale"))
    session.execute(update(Company).where(Company.id == india).values(regions=["India"]))
    detect_at(session, NEW_YEAR)
    assert ids(lines(session, NEW_YEAR).hot) == [india, closed]


@pytest.mark.parametrize("label", ["Remote OK", "India-based"])
def test_a_jobs_label_also_makes_a_new_batch_company_open_to_me(session: Session, label: str) -> None:
    plain, labelled = batch_companies(session, "W27", 2)
    past = NEW_YEAR - timedelta(days=9)
    for company, visa in ((plain, "Unknown"), (labelled, label)):  # Low: neither has a suitable role
        rank(session, open_role(session, company, past, f"j{company}", visa=visa), 35, "Low")
    detect_at(session, NEW_YEAR)
    assert ids(lines(session, NEW_YEAR).hot) == [labelled, plain]


def test_the_strict_sponsorship_rule_is_for_new_batch_companies_only(session: Session) -> None:
    company = startup(session, "acme")
    session.execute(update(Company).where(Company.id == company).values(regions=["Remote"]))
    open_role(session, company, NEW_YEAR - timedelta(days=9), visa="No sponsorship")
    grow(session, company, NEW_YEAR - HOUR)
    assert ids(lines(session, NEW_YEAR).hot) == [company]


def test_a_new_batch_company_whose_every_job_says_no_sponsorship_is_left_out(session: Session) -> None:
    never, some, none = batch_companies(session, "W27", 3)
    # a remote region would save it from the suggester's rule, not from this one
    session.execute(update(Company).where(Company.id == never).values(regions=["Remote"], is_hiring=True))
    past = NEW_YEAR - timedelta(days=9)
    open_role(session, never, past, "n1", visa="No sponsorship")
    open_role(session, some, past, "s1", visa="No sponsorship")
    open_role(session, some, past, "s2", visa="Unknown")
    detect_at(session, NEW_YEAR)
    found = lines(session, NEW_YEAR)
    assert ids(found.hot) == [some, none]
    assert found.held.no_sponsorship == 1


def test_only_the_last_seven_days(session: Session) -> None:
    grow(session, startup(session, "old"), MORNING - timedelta(days=7, hours=1))
    recent = startup(session, "recent")
    grow(session, recent, MORNING - timedelta(days=6, hours=23))
    assert ids(lines(session, MORNING).hot) == [recent]


def test_no_company_twice_and_the_suggestion_carries_the_signal(session: Session) -> None:
    both = suggested(session, "both", MORNING)
    other = startup(session, "other")
    for company in (both, other):
        grow(session, company, MORNING - HOUR)
    found = send(session, MORNING)
    assert (ids(found.shots), ids(found.hot)) == ([both], [other])
    assert found.shots[0].signal == "team 12 to 17"
    assert send(session, EVENING).hot == ()  # its signal was shown with the suggestion


def test_a_company_i_closed_is_hidden_an_expired_suggestion_is_not(session: Session) -> None:
    closed, expired = suggested(session, "closed", MORNING), suggested(session, "expired", MORNING)
    [row] = outreach.history(session, closed)
    outreach.close(session, row.id, now=MORNING)
    later = MORNING + timedelta(days=15)
    assert len(outreach.expire_stale(session, now=later)) == 1
    for company in (closed, expired):
        grow(session, company, later)
    found = lines(session, later)
    assert ids(found.hot) == [expired]
    assert found.held.cooling_off == 1


def test_unreviewed_and_other_tiers_never_appear(session: Session) -> None:
    grow(session, startup(session, "found", source="vc:fund"), MORNING)
    other = startup(session, "other")
    session.execute(update(Company).where(Company.id == other).values(tier="OTHER"))
    grow(session, other, MORNING)
    assert lines(session, MORNING).hot == ()


def test_a_closed_role_is_not_news(session: Session) -> None:
    job_id = open_role(session, startup(session, "acme"), MORNING)
    assert len(lines(session, MORNING).hot) == 1
    session.execute(update(Job).where(Job.id == job_id).values(status="stale"))
    found = lines(session, MORNING)
    assert found.hot == ()
    assert found.held.closed_roles == 1


def test_a_yc_role_merged_into_its_board_job_follows_the_board_job(session: Session) -> None:
    company = startup(session, "acme")
    yc = open_role(session, company, MORNING - HOUR, "yc1", yc=True)
    board = open_role(session, company, MORNING - HOUR, "board1")
    session.execute(update(Job).where(Job.id == yc).values(status="stale", merged_into_id=board))
    [news] = lines(session, MORNING).hot[0].news  # one role, not two
    assert news.code == f"J{board}"
    session.execute(update(Job).where(Job.id == board).values(status="stale"))
    assert lines(session, MORNING).hot == ()
    session.execute(update(Job).where(Job.id == yc).values(status="active"))  # YC still lists it
    assert ids(lines(session, MORNING).hot) == [company]


def test_only_new_roles_that_pass_my_filter_are_news(session: Session) -> None:
    mixed, none = startup(session, "mixed"), startup(session, "none")
    fits = open_role(session, mixed, MORNING - 2 * HOUR, "fits")
    open_role(session, mixed, MORNING - HOUR, "newer", title="Forward Deployed Engineer")
    open_role(session, none, MORNING, "senior", min_yoe=8)
    open_role(session, none, MORNING, "french", title="Backend Engineer - French Speaking")
    found = lines(session, MORNING)
    assert ids(found.hot) == [mixed]
    assert [news.code for news in found.hot[0].news] == [f"J{fits}"]  # not simply the latest
    assert found.held.not_matching == 3


def test_team_growth_shows_without_the_roles_i_cannot_take(session: Session) -> None:
    company = startup(session, "acme")
    grow(session, company, MORNING)
    open_role(session, company, MORNING, title="Solutions Engineer")
    [line] = lines(session, MORNING).hot
    assert (line.signal, line.news) == ("team 12 to 17", ())


def test_a_first_engineering_post_must_pass_the_filter_too(session: Session) -> None:
    fits = startup(session, "fits")
    open_role(session, fits, MORNING, title="Founding Engineer", first=True)
    open_role(session, startup(session, "robots"), MORNING, "j2", title="Robotics Engineer", first=True)
    found = lines(session, MORNING)
    assert ids(found.hot) == [fits]
    assert [news.news for news in found.hot[0].news] == ["First engineering role today"]
    assert found.held.not_matching == 2  # its first_eng_post and its new_role


def test_a_later_suitable_role_is_news_after_an_unsuitable_first_post(session: Session) -> None:
    """Through the real detection: the first post is no news, the next role that fits is."""
    company = startup(session, "robots")
    first_crawl = repo.start_run(session)
    source = Source(
        company_id=company, kind="platform", platform="ashby", tenant="r", first_crawl_run_id=first_crawl
    )
    session.add(source)
    session.flush()

    def post(job_id: str, title: str, at: datetime) -> int:
        job = Job(
            company_id=company,
            source_id=source.id,
            source_job_id=job_id,
            title=title,
            location_raw="Remote",
            url="https://example.com/j",
            first_seen=at,
            first_seen_run_id=repo.start_run(session),
        )
        session.add(job)
        session.flush()
        detect(session, at)
        session.execute(update(Signal).where(Signal.dedupe_key == job_id).values(created_at=at))
        return job.id

    post("a", "Robot Learning Engineer", MORNING)
    kinds = session.scalars(select(Signal.kind).where(Signal.dedupe_key == "a").order_by(Signal.kind)).all()
    assert kinds == ["first_eng_post", "new_role"]
    assert send(session, MORNING).hot == ()

    later = post("b", "Senior Backend Engineer", NEXT_DAY)
    assert session.scalars(select(Signal.kind).where(Signal.dedupe_key == "b")).all() == ["new_role"]
    [line] = send(session, NEXT_DAY).hot
    assert [(news.news, news.code) for news in line.news] == [("New role today", f"J{later}")]


def test_a_role_already_emailed_as_a_job_is_not_shown_again(session: Session) -> None:
    """More companies than fit: a waiting company's role goes out as a job line, then is no news."""
    companies = [startup(session, f"co{i}") for i in range(6)]
    jobs = [open_role(session, c, MORNING - i * HOUR, f"j{i}") for i, c in enumerate(companies)]
    first = lines(session, MORNING)
    assert ids(first.hot) == companies[:5]
    run_id = repo.start_run(session)
    repo.begin_digest(session, run_id, [jobs[5]], "<sent@test>")
    for state, hot in ((repo.DIGEST_SENT, companies[:5]), (repo.DIGEST_FAILED, companies[:5])):
        session.execute(update(Run).where(Run.id == run_id).values(digest_status=state))
        found = lines(session, MORNING)
        assert ids(found.hot) == hot
        sent = state == repo.DIGEST_SENT
        assert (found.held.already_sent, found.held.waiting) == ((1, 0) if sent else (0, 1))


@pytest.mark.parametrize(
    ("fit", "profile_hash", "shown"),
    [("Low", HASH, False), ("Medium", HASH, True), ("Low", "x" * 64, True), (None, HASH, True)],
)
def test_a_role_ranked_low_for_the_current_profile_is_no_news(
    session: Session, fit: str | None, profile_hash: str, shown: bool
) -> None:
    company = startup(session, "acme")
    job_id = open_role(session, company, MORNING)
    if fit is not None:
        rank(session, job_id, 30, fit, profile_hash)
    found = send(session, MORNING)
    assert ids(found.hot) == ([company] if shown else [])
    assert found.held.ranked_low == (0 if shown else 1)
    assert (company in digest_items.companies_shown(session)) is shown  # no news: not shown, not recorded


def test_take_your_shot_leaves_out_the_same_roles_but_keeps_the_company(session: Session) -> None:
    company = suggested(session, "acme", MORNING)
    low = open_role(session, company, MORNING, "low")
    listed = open_role(session, company, MORNING, "listed")
    open_role(session, company, MORNING, "unranked")
    rank(session, low, 30, "Low")
    found = lines(session, MORNING, in_email=frozenset({listed}))
    [line] = found.shots
    assert [news.code for news in line.news] == [f"J{listed + 1}"]
    assert (found.held.ranked_low, found.held.in_this_email) == (1, 1)
    assert "1 in this email's jobs, 0 already emailed, 0 not ranked yet, 1 ranked Low" in (
        found.summary() or ""
    )


def test_a_company_that_never_sponsors_is_left_out(session: Session) -> None:
    never, some = startup(session, "never"), startup(session, "some")
    for company in (never, some):
        open_role(session, company, MORNING, f"no{company}", visa="No sponsorship")
        grow(session, company, MORNING)
    open_role(session, some, MORNING, "yes", visa="Unknown")
    found = lines(session, MORNING)
    assert ids(found.hot) == [some]
    assert found.held.no_sponsorship == 1


def test_at_most_three_roles_then_a_count(session: Session) -> None:
    company = startup(session, "acme")
    for i in range(5):
        open_role(session, company, MORNING - i * HOUR, f"j{i}")
    [line] = lines(session, MORNING).hot
    assert (len(line.news), line.more_news) == (3, 2)


def test_the_size_on_the_line_is_the_current_one(session: Session) -> None:
    company = startup(session, "acme")
    grow(session, company, MORNING)  # 12 -> 17
    session.execute(update(Company).where(Company.id == company).values(team_size=19))  # grew again since
    [line] = lines(session, MORNING).hot
    assert line.facts.startswith("19 people")
    session.execute(update(Company).where(Company.id == company).values(team_size=17))
    [line] = lines(session, MORNING).hot
    assert line.facts.startswith("17 people")


def test_an_emailed_job_the_title_check_now_rejects_is_not_emailed_again(
    session: Session, settings: Settings
) -> None:
    job_id = add_jobs(session, "1")["1"]
    mailer = FakeMailer()
    step(session, settings, mailer)
    session.execute(update(Job).where(Job.id == job_id).values(title="Backend Engineer (French Speaking)"))
    assert step(session, settings, mailer)[0] == ["digest: no new jobs, no email"]
    assert len(mailer.sent) == 1


def test_why_you_only_from_a_fit_for_the_current_profile(session: Session) -> None:
    now_fit, old_fit = startup(session, "now"), startup(session, "old")
    for company, profile_hash in ((now_fit, HASH), (old_fit, "x" * 64)):
        grow(session, company, MORNING)
        fit = CachedFit(company, profile_hash, "m", 80, "Because.", "Angle.", 0, MORNING)
        store.save_fits(session, [fit])
    assert {line.company_id: line.why_you for line in lines(session, MORNING).hot} == {
        now_fit: "Because.",
        old_fit: None,
    }


def test_clear_unshown_frees_suggestions_of_a_failed_send(session: Session) -> None:
    suggested(session, "acme", MORNING)
    send(session, MORNING, ok=False)
    assert len(store.unshown_suggestions(session)) == 1
    send(session, EVENING)
    assert store.unshown_suggestions(session) == []


# --- through digest_step ----------------------------------------------------------------------------


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """The run's clock and the database's agree, whatever the day."""
    now = datetime.now(UTC)
    monkeypatch.setattr(run_module, "now_utc", lambda: now)
    return now


def step(
    session: Session, settings: Settings, mailer: FakeMailer, *, dry_run: bool = False
) -> tuple[list[str], int, int]:
    run_id = repo.start_run(session)
    session.commit()
    out, code = digest_step(
        session, PROFILE, run_id=run_id, settings=settings, dry_run=dry_run, mailer_factory=lambda _: mailer
    )
    return out, code, run_id


def test_a_signals_only_digest_is_sent_and_its_numbers_recorded_first(
    session: Session, settings: Settings, frozen: datetime
) -> None:
    companies = [startup(session, f"co{i}") for i in range(3)]
    for i, company in enumerate(companies):
        grow(session, company, frozen - (i + 1) * HOUR)
    mailer = FakeMailer()
    seen: list[list[tuple[int, str, int]]] = []

    def inspect() -> None:
        stmt = select(DigestItem.number, DigestItem.kind, DigestItem.ref_id).order_by(DigestItem.number)
        seen.append([(r.number, r.kind, r.ref_id) for r in session.execute(stmt)])

    mailer.on_send = inspect
    out, code, run_id = step(session, settings, mailer)
    assert code == 0
    assert seen == [[(n, "company", c) for n, c in enumerate(companies, 1)]]
    assert str(mailer.sent[0]["Subject"]).startswith("3 startups with news")
    assert "3 hot signals, 0 take your shot" in out[-1]
    assert not any("Co0" in line for line in out)  # counts only
    resolved = digest_items.resolve(session, run_id, 2)
    assert resolved is not None
    assert resolved.target.id == companies[1]
    assert step(session, settings, mailer)[0] == ["digest: no new jobs, no email"]


def plain_text(mailer: FakeMailer) -> str:
    body = mailer.sent[-1].get_body(preferencelist=("plain",))
    assert body is not None
    return body.get_content()


def test_a_new_medium_role_with_a_signal_is_in_the_email_once(
    session: Session, settings: Settings, frozen: datetime
) -> None:
    company = startup(session, "acme")
    job_id = open_role(session, company, frozen - HOUR)
    rank(session, job_id, 60, "Medium")
    mailer = FakeMailer()
    out, _, _ = step(session, settings, mailer)
    text_part = plain_text(mailer)
    assert text_part.count(f"J{job_id}") == 1
    assert "Can apply" in text_part
    assert "Hot signals" not in text_part
    assert str(mailer.sent[0]["Subject"]).startswith("1 new: 1 Startup [")
    assert any("1 in this email's jobs" in line for line in out)
    assert session.scalars(select(DigestItem)).all() == []  # not shown, so not recorded


@pytest.mark.parametrize("fit", ["Medium", "Low"])
def test_team_growth_still_shows_without_the_role(
    session: Session, settings: Settings, frozen: datetime, fit: str
) -> None:
    company = startup(session, "acme")
    job_id = open_role(session, company, frozen - HOUR)
    rank(session, job_id, 60 if fit == "Medium" else 30, fit)
    grow(session, company, frozen - HOUR)
    mailer = FakeMailer()
    step(session, settings, mailer)
    text_part = plain_text(mailer)
    assert "1. Acme" in text_part
    assert "Signal: team 12 to 17" in text_part
    assert text_part.count(f"J{job_id}") == (1 if fit == "Medium" else 0)
    assert "New role" not in text_part


def test_a_dry_run_records_nothing(session: Session, settings: Settings, frozen: datetime) -> None:
    grow(session, startup(session, "acme"), frozen - HOUR)
    out, code, run_id = step(session, settings, FakeMailer(), dry_run=True)
    assert code == 0
    assert "dry run, not sent" in out[-1]
    assert session.scalars(select(DigestItem)).all() == []
    assert status(session, run_id) is None


def test_job_codes_are_the_same_after_a_failed_send(session: Session, settings: Settings) -> None:
    code = f"J{add_jobs(session, '1')['1']}"
    mailer = FakeMailer(fail_sends=1)
    step(session, settings, mailer)
    add_jobs(session, "2")
    step(session, settings, mailer)
    body = mailer.sent[0].get_body(preferencelist=("plain",))
    assert body is not None
    assert f"| {code}\n" in body.get_content()


def test_a_footer_bug_costs_only_the_footer(
    session: Session, settings: Settings, frozen: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    grow(session, startup(session, "acme"), frozen - HOUR)
    backup = IngestRun(name="backup", status="ok", counts={"kind": "nightly"}, started_at=frozen - HOUR)
    session.add(backup)  # without one, the email rightly has a warning

    def broken(*_: object) -> str:
        raise ValueError("private")

    monkeypatch.setattr(run_module, "footer_text", broken)
    mailer = FakeMailer()
    out, code, _ = step(session, settings, mailer)
    assert code == 0
    assert "digest footer: failed (ValueError)" in out
    body = mailer.sent[0].get_body(preferencelist=("plain",))
    assert body is not None
    assert "1. Acme" in body.get_content()
    assert "Warning" not in body.get_content()


def test_a_startups_bug_costs_a_warning_not_the_jobs(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_jobs(session, "1")

    def broken(session: Session, **_: object) -> StartupLines:
        session.execute(text("SELECT private_value FROM no_such_table"))
        raise AssertionError

    monkeypatch.setattr(run_module, "startup_lines", broken)
    mailer = FakeMailer()
    out, code, _ = step(session, settings, mailer)
    assert code == 0
    assert "startup sections: failed (ProgrammingError)" in out
    assert "private_value" not in "".join(out)
    body = mailer.sent[0].get_body(preferencelist=("plain",))
    assert body is not None
    assert f"Warning: {run_module.STARTUPS_FAILED}" in body.get_content()


def test_a_slow_run_is_a_warning_beside_the_others(
    session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_jobs(session, "1")

    def broken(session: Session, **_: object) -> StartupLines:
        raise AssertionError

    monkeypatch.setattr(run_module, "startup_lines", broken)
    mailer = FakeMailer()
    run_id = repo.start_run(session)
    session.commit()
    times = iter([0.0])
    clock = run_times.RunClock(StepTimer(lambda: next(times, 1000.0)))
    run_module.start_clock(session, clock)
    _, code = digest_step(
        session,
        PROFILE,
        run_id=run_id,
        settings=settings,
        dry_run=False,
        clock=clock,
        mailer_factory=lambda _: mailer,
    )
    assert code == 0
    body = mailer.sent[0].get_body(preferencelist=("plain",))
    assert body is not None
    assert "Warning: This run used about 17 of its 20 minutes." in body.get_content()
    assert f"Warning: {run_module.STARTUPS_FAILED}" in body.get_content()
    assert clock.warned
