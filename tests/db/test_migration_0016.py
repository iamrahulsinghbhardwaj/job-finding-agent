"""Migration 0016 on data written at 0015: company_fit.prompt_hash, '' on existing rows (so every
cached fit is stale), and the downgrade.

Uses its own schema (migrated to 0015, filled, then upgraded), dropped at the end.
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
def at_0015(test_db: DbHandle) -> Iterator[tuple[Connection, Config]]:
    schema = f"test_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    with test_db.engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.attributes["connection"] = conn
        config.attributes["schema"] = schema
        try:
            command.upgrade(config, "0015")
            conn.execute(text(f'SET search_path TO "{schema}"'))
            yield conn, config
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.commit()


def _columns(conn: Connection) -> set[str]:
    sql = (
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'company_fit'"
    )
    return set(conn.execute(text(sql)).scalars())


def test_existing_fits_get_an_empty_prompt_hash_and_downgrade_drops_it(
    at_0015: tuple[Connection, Config],
) -> None:
    conn, config = at_0015
    company = conn.execute(
        text("INSERT INTO company (slug, name, tier) VALUES ('acme', 'Acme', 'T1_STARTUP') RETURNING id")
    ).scalar_one()
    conn.execute(
        text(
            "INSERT INTO company_fit (company_id, effective_profile_hash, model, fit, why_you, angle,"
            " scored_at) VALUES (:c, :h, 'm', 70, 'w', 'a', :at)"
        ),
        {"c": company, "h": "e" * 64, "at": AT},
    )
    conn.commit()
    command.upgrade(config, "0016")
    assert conn.execute(text("SELECT prompt_hash FROM company_fit")).scalar_one() == ""
    conn.commit()
    command.downgrade(config, "0015")
    assert "prompt_hash" not in _columns(conn)
