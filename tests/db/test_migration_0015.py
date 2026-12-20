"""Migration 0015 on data written at 0014: the "expired" status, the open-row index that leaves it
out, score_json and company_fit; and the downgrade, which turns expired rows back into closed ones.

Uses its own schema (migrated to 0014, filled, then upgraded), dropped at the end.
"""

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

from tests.db.conftest import REPO_ROOT, DbHandle

AT = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def at_0014(test_db: DbHandle) -> Iterator[tuple[Connection, Config]]:
    schema = f"test_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    with test_db.engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.commit()
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.attributes["connection"] = conn
        config.attributes["schema"] = schema
        try:
            command.upgrade(config, "0014")
            conn.execute(text(f'SET search_path TO "{schema}"'))
            yield conn, config
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            conn.commit()


def _company(conn: Connection, slug: str) -> int:
    sql = "INSERT INTO company (slug, name, tier) VALUES (:slug, :slug, 'T1_STARTUP') RETURNING id"
    return conn.execute(text(sql), {"slug": slug}).scalar_one()


def _outreach(conn: Connection, company: int, status: str) -> int:
    sql = (
        "INSERT INTO outreach (company_id, status, last_action_at) "
        "VALUES (:company, :status, :at) RETURNING id"
    )
    return conn.execute(text(sql), {"company": company, "status": status, "at": AT}).scalar_one()


def test_upgrade_adds_expired_and_keeps_rows(at_0014: tuple[Connection, Config]) -> None:
    conn, config = at_0014
    acme = _company(conn, "acme")
    closed = _outreach(conn, acme, "closed")
    conn.commit()
    command.upgrade(config, "0015")

    expired = _outreach(conn, acme, "expired")
    _outreach(conn, acme, "suggested")  # an expired row does not count as open
    assert (
        conn.execute(text("SELECT status FROM outreach WHERE id = :id"), {"id": closed}).scalar_one()
        == "closed"
    )
    assert (
        conn.execute(text("SELECT score_json FROM outreach WHERE id = :id"), {"id": expired}).scalar_one()
        is None
    )
    conn.execute(
        text(
            "INSERT INTO company_fit (company_id, effective_profile_hash, model, fit, why_you, angle,"
            " scored_at) VALUES (:c, :h, 'm', 70, 'w', 'a', :at)"
        ),
        {"c": acme, "h": "e" * 64, "at": AT},
    )
    assert conn.execute(text("SELECT signal_watermark FROM company_fit")).scalar_one() == 0


def test_two_open_rows_are_still_refused(at_0014: tuple[Connection, Config]) -> None:
    conn, config = at_0014
    acme = _company(conn, "acme")
    conn.commit()
    command.upgrade(config, "0015")
    _outreach(conn, acme, "suggested")
    with pytest.raises(IntegrityError):
        _outreach(conn, acme, "drafted")


def test_downgrade_turns_expired_into_closed(at_0014: tuple[Connection, Config]) -> None:
    conn, config = at_0014
    conn.commit()
    command.upgrade(config, "0015")
    row = _outreach(conn, _company(conn, "acme"), "expired")
    conn.commit()
    command.downgrade(config, "0014")
    assert (
        conn.execute(text("SELECT status FROM outreach WHERE id = :id"), {"id": row}).scalar_one() == "closed"
    )
    with pytest.raises(IntegrityError):
        _outreach(conn, _company(conn, "beta"), "expired")
