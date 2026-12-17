"""The YC jobs dry run reads nothing migration 0014 adds: its company query runs on a database at 0013."""

import time
import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from jobagent.db import yc_jobs as store
from tests.db.conftest import REPO_ROOT, DbHandle, needs_db

pytestmark = needs_db


@pytest.fixture
def at_0013(test_db: DbHandle) -> Iterator[Connection]:
    schema = f"test_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    with test_db.engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.attributes["connection"] = conn
        config.attributes["schema"] = schema
        try:
            command.upgrade(config, "0013")
            conn.execute(text(f'SET search_path TO "{schema}"'))
            yield conn
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.commit()


def test_targets_before_migration_0014(at_0013: Connection) -> None:
    at_0013.execute(
        text(
            "INSERT INTO company (slug, name, tier, source_list, is_hiring) "
            "VALUES ('acme', 'Acme', 'T1_STARTUP', 'yc', true), ('idle', 'Idle', 'T1_STARTUP', 'yc', false)"
        )
    )
    found, bad = store.targets(Session(bind=at_0013), frozenset())
    assert [t.company.slug for t in found] == ["acme"]
    assert bad == 0
    assert found[0].source_id is None  # never fetched: the dry run creates nothing
