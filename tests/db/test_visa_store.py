"""job.visa_label in the database (skipped unless TEST_DATABASE_URL is set): set on insert, refreshed
from listings with a description, kept from listings without one, recomputed from a full posting."""

from datetime import UTC, datetime

from pydantic import HttpUrl
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobagent.core import models as core
from jobagent.core.llm import LlmLedger
from jobagent.core.models import JobDetail, NormalizedJob, RawJob
from jobagent.db import repo
from jobagent.db.models import Job
from jobagent.pipeline.normalize import normalize
from jobagent.pipeline.rank import rank_survivors
from jobagent.pipeline.visa import NO_SPONSORSHIP, SPONSORS, UNKNOWN
from tests.db.conftest import needs_db
from tests.db.test_rank_store import answer, sync
from tests.fakes import FakeSource
from tests.llm_fakes import FakeOpenAI, WordTokenizer

pytestmark = needs_db

SOURCE = "ashby:acme"


def acme() -> core.Company:
    return core.Company(
        slug="acme",
        name="Acme",
        tier=core.Tier.T1_STARTUP,
        india_presence=False,
        europe_presence=False,
        us_transfer_path=False,
        sources=[core.SourceConfig(platform=core.Platform.ASHBY, tenant="acme")],
    )


def job(description: str | None, job_id: str = "1") -> NormalizedJob:
    raw = RawJob(
        source_job_id=job_id,
        company_slug="acme",
        title="Founding Engineer",
        location_raw="San Francisco, CA",
        url=HttpUrl(f"https://jobs.ashbyhq.com/acme/{job_id}"),
        posted_at=datetime(2026, 12, 1, tzinfo=UTC),
        raw={},
        has_description=description is not None,
        description_text=description or "",
        min_yoe=4,
    )
    return normalize(raw, source=SOURCE)


def upsert(session: Session, jobs: list[NormalizedJob]) -> int:
    source_id = repo.sync_registry(session, [acme()])[("acme", "ashby", "acme")]
    run_id = repo.start_run(session)
    repo.upsert_jobs(session, run_id=run_id, source_id=source_id, jobs=jobs, complete=False)
    return run_id


def stored(session: Session) -> str | None:
    session.expire_all()
    return session.scalars(select(Job.visa_label).where(Job.source_job_id == "1")).one()


def test_label_is_stored_and_refreshed_only_from_a_description(session: Session) -> None:
    upsert(session, [job("We offer visa sponsorship.")])
    assert stored(session) == SPONSORS
    upsert(session, [job("We will not sponsor visas.")])
    assert stored(session) == NO_SPONSORSHIP  # the posting changed: refreshed
    upsert(session, [job(None)])
    assert stored(session) == NO_SPONSORSHIP  # a listing without text says nothing: kept
    upsert(session, [job("A posting that says nothing about visas.")])
    assert stored(session) == UNKNOWN


async def test_full_posting_recomputes_the_label(session: Session) -> None:
    jobs = [job(None)]
    run_id = upsert(session, jobs)
    assert stored(session) == UNKNOWN
    source = FakeSource(
        [],
        details={
            "1": JobDetail(source_job_id="1", description_text="Visa sponsorship available.", min_yoe=4)
        },
    )
    await rank_survivors(
        session,
        jobs,
        {"acme": acme()},
        sources={SOURCE: source},
        client=FakeOpenAI(answer()).client,
        profile=sync(),
        model="gpt-5.4-nano",
        tokenizer=WordTokenizer(),
        token_budget=10_000_000,
        ledger=LlmLedger(),
        run_id=run_id,
    )
    assert stored(session) == SPONSORS
