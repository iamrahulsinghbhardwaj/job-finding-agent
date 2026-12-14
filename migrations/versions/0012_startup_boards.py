"""Startup board crawl (Brick 24): job display fields, board rotation and failure state.

- job.workplace_type (remote / hybrid / onsite, as the board says), job.pay_text (the board's own pay
  summary) and job.secondary_locations (other locations of a multi-location posting). Display only:
  a job's identity, its country, the Tier 1 location filter and dedupe use location_raw alone.
- source.last_crawled_at: rotation (oldest-crawled first) for startup boards.
- source.failed_runs: consecutive runs a startup board was gone (404/410) or belonged to another
  company; at 3 the source goes stale (source.status "stale") and back to board detection.
- board_check.outcome gains "stale".

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD = "'found', 'not_found', 'mismatch', 'blocked', 'failed', 'not_started'"
_NEW = _OLD + ", 'stale'"


def upgrade() -> None:
    op.add_column("job", sa.Column("workplace_type", sa.String(length=10), nullable=True))
    op.add_column("job", sa.Column("pay_text", sa.String(length=200), nullable=True))
    op.add_column("job", sa.Column("secondary_locations", sa.Text(), nullable=True))
    op.add_column("source", sa.Column("last_crawled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "source", sa.Column("failed_runs", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.drop_constraint(op.f("ck_board_check_outcome"), "board_check", type_="check")
    op.create_check_constraint(op.f("ck_board_check_outcome"), "board_check", f"outcome IN ({_NEW})")


def downgrade() -> None:
    op.execute("UPDATE board_check SET outcome = 'not_found' WHERE outcome = 'stale'")
    op.drop_constraint(op.f("ck_board_check_outcome"), "board_check", type_="check")
    op.create_check_constraint(op.f("ck_board_check_outcome"), "board_check", f"outcome IN ({_OLD})")
    op.drop_column("source", "failed_runs")
    op.drop_column("source", "last_crawled_at")
    op.drop_column("job", "secondary_locations")
    op.drop_column("job", "pay_text")
    op.drop_column("job", "workplace_type")
