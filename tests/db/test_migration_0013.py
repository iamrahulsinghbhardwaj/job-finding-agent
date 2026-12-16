"""Migration 0013's backfill of source.first_crawl_run_id and company_size, on data written at 0012.

Uses its own schema (migrated to 0012, filled, then upgraded to 0013), dropped at the end.
"""

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text

from tests.db.conftest import REPO_ROOT, DbHandle

AT = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def at_0012(test_db: DbHandle) -> Iterator[tuple[Connection, Config]]:
    schema = f"test_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    with test_db.engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.attributes["connection"] = conn
        config.attributes["schema"] = schema
        try:
            command.upgrade(config, "0012")
            conn.execute(text(f'SET search_path TO "{schema}"'))
            yield conn, config
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.commit()


def _insert(conn: Connection, sql: str, **values: object) -> int:
    return conn.execute(text(sql + " RETURNING id"), values).scalar_one()


def test_backfill_first_crawl_and_size(at_0012: tuple[Connection, Config]) -> None:
    conn, config = at_0012
    run_sql = "INSERT INTO run (started_at) VALUES (:at)"
    runs = [_insert(conn, run_sql, at=AT.replace(day=day)) for day in (1, 2, 3)]
    company = _insert(
        conn,
        "INSERT INTO company (slug, name, tier, team_size) VALUES ('acme', 'Acme', 'T1_STARTUP', 12)",
    )
    _insert(conn, "INSERT INTO company (slug, name, tier) VALUES ('nosize', 'No Size', 'T1_STARTUP')")
    source_sql = (
        "INSERT INTO source (company_id, kind, platform, tenant, last_crawled_at) "
        "VALUES (:company, 'platform', :platform, 'acme', :crawled)"
    )
    # a board with jobs, crawled last in run 3: its earliest job came in run 2
    crawled = AT.replace(day=3, hour=1)
    with_jobs = _insert(conn, source_sql, company=company, platform="ashby", crawled=crawled)
    for run, job_id in ((runs[2], "late"), (runs[1], "early")):
        conn.execute(
            text(
                "INSERT INTO job (company_id, source_id, source_job_id, title, url, first_seen_run_id) "
                "VALUES (:company, :source, :job_id, 'Engineer', 'https://example.com/j', :run)"
            ),
            {"company": company, "source": with_jobs, "job_id": job_id, "run": run},
        )
    # a board with no jobs, last crawled during run 2 (run 3 started after it)
    empty = _insert(conn, source_sql, company=company, platform="lever", crawled=AT.replace(day=2, hour=1))
    # never crawled: stays NULL (its first crawl will set it)
    never = _insert(conn, source_sql, company=company, platform="greenhouse", crawled=None)

    conn.commit()  # the migration opens its own transaction; this schema is dropped afterwards
    command.upgrade(config, "0013")
    conn.execute(text(f'SET search_path TO "{config.attributes["schema"]}"'))

    first = {row[0]: row[1] for row in conn.execute(text("SELECT id, first_crawl_run_id FROM source"))}
    assert first == {with_jobs: runs[1], empty: runs[1], never: None}
    sizes = conn.execute(text("SELECT company_id, team_size FROM company_size")).all()
    assert [tuple(row) for row in sizes] == [(company, 12)]
