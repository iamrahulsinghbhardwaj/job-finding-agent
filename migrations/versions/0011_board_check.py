"""Board detection (Brick 23): company.regions, company.is_hiring and board_check.

- company.regions: the YC directory's region labels (e.g. "India", "Remote"), filled by the YC
  ingestion; orders board detection (older batches by region, then the newest batches).
- company.is_hiring: the YC directory's hiring flag, refreshed daily by the YC ingestion (None:
  unknown, e.g. companies.yaml rows); hiring companies are checked first within each group.
  is_hiring is refreshed only for companies the YC run returns; it can stay True after a company
  stops hiring. Use it only to order board checks, never for ranking, digest content or outreach
  decisions. Actual openings come from crawled boards.
- board_check: one row per company, the last board-detection outcome:
  found | not_found | mismatch | blocked | failed | not_started (an upcoming YC batch: no requests
  made, retry_after = the batch start). retry_after: when to look again (None: never automatically:
  found, or blocked by the site). error: type and host only.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column(
        "company",
        sa.Column("regions", sa.ARRAY(sa.String(length=60)), server_default=sa.text("'{}'"), nullable=False),
    )
    op.add_column("company", sa.Column("is_hiring", sa.Boolean(), nullable=True))
    op.create_table(
        "board_check",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(length=12), nullable=False),
        sa.Column("platform", sa.String(length=30), nullable=True),
        sa.Column("tenant", sa.String(length=200), nullable=True),
        sa.Column("checked_at", _TS, server_default=sa.text("now()"), nullable=False),
        sa.Column("retry_after", _TS, nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "outcome IN ('found', 'not_found', 'mismatch', 'blocked', 'failed', 'not_started')",
            name=op.f("ck_board_check_outcome"),
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["company.id"], name=op.f("fk_board_check_company_id_company"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_board_check")),
        sa.UniqueConstraint("company_id", name=op.f("uq_board_check_company_id")),
    )
    op.create_index(op.f("ix_board_check_checked_at"), "board_check", ["checked_at"])


def downgrade() -> None:
    op.drop_index(op.f("ix_board_check_checked_at"), table_name="board_check")
    op.drop_table("board_check")
    op.drop_column("company", "is_hiring")
    op.drop_column("company", "regions")
