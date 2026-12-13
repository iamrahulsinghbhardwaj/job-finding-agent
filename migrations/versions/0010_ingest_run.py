"""ingest_run: one row per company-directory ingestion (YC), for the daily cadence and the stop rule.

status: running -> ok | failed | blocked. "blocked" (a 403, a challenge page, or robots.txt now
covering the directory) disables the ingestion until I clear it on purpose (jobs.yc --unblock).
counts: counts only (by batch, by region, by outcome). error: type and host only, never bodies.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "ingest_run",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=30), nullable=False),
        sa.Column("started_at", _TS, server_default=sa.text("now()"), nullable=False),
        sa.Column("finished_at", _TS, nullable=True),
        sa.Column("status", sa.String(length=10), server_default=sa.text("'running'"), nullable=False),
        sa.Column("counts", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'ok', 'failed', 'blocked', 'unblocked')", name=op.f("ck_ingest_run_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ingest_run")),
    )
    op.create_index(op.f("ix_ingest_run_name_started_at"), "ingest_run", ["name", "started_at"])


def downgrade() -> None:
    op.drop_index(op.f("ix_ingest_run_name_started_at"), table_name="ingest_run")
    op.drop_table("ingest_run")
