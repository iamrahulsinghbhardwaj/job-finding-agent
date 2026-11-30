"""db/digest_items against the test database: a number in an email maps back to its job or company."""

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jobagent.db import digest_items, repo
from jobagent.db.models import Company, Job
from tests.db.conftest import needs_db
from tests.db.phase2_helpers import startup
from tests.db.test_digest_store import job, seed

pytestmark = needs_db


def test_numbers_resolve_to_the_right_job_or_company(session: Session) -> None:
    job_ids = seed(session, {"acme": [job("acme", "1"), job("acme", "2")]})
    company = startup(session, "rocket")
    run_id = repo.start_run(session)
    items = [(1, "job", job_ids[("acme", "1")]), (2, "job", job_ids[("acme", "2")]), (3, "company", company)]
    assert digest_items.record_items(session, run_id, items) == 3

    first = digest_items.resolve(session, run_id, 2)
    assert first is not None
    assert first.kind == "job"
    assert isinstance(first.target, Job)
    assert first.target.source_job_id == "2"
    third = digest_items.resolve(session, run_id, 3)
    assert third is not None
    assert isinstance(third.target, Company)
    assert third.target.slug == "rocket"
    assert digest_items.resolve(session, run_id, 4) is None


def test_numbers_are_unique_per_run_only(session: Session) -> None:
    company = startup(session)
    run_a, run_b = repo.start_run(session), repo.start_run(session)
    digest_items.record_items(session, run_a, [(3, "company", company)])
    digest_items.record_items(session, run_b, [(3, "company", company)])  # another run's 3: fine
    with pytest.raises(IntegrityError), session.begin_nested():
        digest_items.record_items(session, run_a, [(3, "company", company)])
    with pytest.raises(IntegrityError), session.begin_nested():
        digest_items.record_items(session, run_a, [(9, "signal", company)])  # unknown kind


def test_a_deleted_target_resolves_to_none(session: Session) -> None:
    company = startup(session, "gone")
    run_id = repo.start_run(session)
    digest_items.record_items(session, run_id, [(1, "company", company)])
    session.execute(delete(Company).where(Company.id == company))
    session.expire_all()
    assert digest_items.resolve(session, run_id, 1) is None
    assert digest_items.record_items(session, run_id, []) == 0
