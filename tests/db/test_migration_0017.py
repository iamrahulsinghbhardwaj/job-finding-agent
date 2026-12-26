"""Migration 0017 on data written at 0016: two nullable columns, nothing rewritten, and the downgrade.

Uses its own schema (migrated to 0016, filled, then upgraded), dropped at the end.
"""

import time
import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, select, text
from sqlalchemy.orm import Session

from jobagent.db.models import Outreach
from tests.db.conftest import REPO_ROOT, DbHandle, needs_db

pytestmark = needs_db


@pytest.fixture
def at_0016(test_db: DbHandle) -> Iterator[tuple[Connection, Config]]:
    schema = f"test_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    with test_db.engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.attributes["connection"] = conn
        config.attributes["schema"] = schema
        try:
            command.upgrade(config, "0016")
            conn.execute(text(f'SET search_path TO "{schema}"'))
            yield conn, config
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.commit()


def test_rows_stay_and_the_columns_come_and_go(at_0016: tuple[Connection, Config]) -> None:
    conn, config = at_0016
    conn.execute(
        text("INSERT INTO company (slug, name, tier) VALUES ('acme', 'Acme', 'T1_STARTUP') RETURNING id")
    )
    conn.execute(
        text(
            "INSERT INTO outreach (company_id, status, last_action_at) "
            "SELECT id, 'suggested', now() FROM company"
        )
    )
    conn.execute(text("INSERT INTO command (gmail_message_id, raw_text) VALUES ('m1', 'draft 1')"))
    conn.commit()
    row = Session(bind=conn).scalars(select(Outreach)).one()
    assert row.status == "suggested"  # whole rows can be read before the migration (deferred column)
    conn.rollback()
    command.upgrade(config, "0017")
    assert conn.execute(text("SELECT draft_requested_at FROM outreach")).scalar_one() is None
    assert conn.execute(text("SELECT reported_run_id FROM command")).scalar_one() is None
    run_id = conn.execute(text("INSERT INTO run DEFAULT VALUES RETURNING id")).scalar_one()
    conn.execute(text("UPDATE command SET reported_run_id = :r"), {"r": run_id})
    conn.execute(text("DELETE FROM run"))
    assert conn.execute(text("SELECT reported_run_id FROM command")).scalar_one() is None
    conn.commit()
    command.downgrade(config, "0016")
    assert conn.execute(text("SELECT status FROM outreach")).scalar_one() == "suggested"
    assert conn.execute(text("SELECT raw_text FROM command")).scalar_one() == "draft 1"
