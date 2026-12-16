"""Signals from data we already collect (Brick 26): team size history and each source's first crawl.

- company_size: one row when a company's team size is first seen and one each time it changes
  (team_growth compares today's size with the size stored 30+ days ago). Seeded with today's sizes.
- source.first_crawl_run_id: the run that first stored the source's listing. Jobs first seen in that
  run were already open when the board was found, so they are never new_role / first_eng_post.
  Backfilled: the earliest run that stored one of the source's jobs, else (a board crawled with no
  jobs) the last run that started before its last crawl.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "company_size",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("team_size", sa.Integer(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["company_id"],
            ["company.id"],
            name=op.f("fk_company_size_company_id_company"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_company_size")),
    )
    op.create_index(
        "ix_company_size_company_id_observed_at", "company_size", ["company_id", "observed_at"], unique=False
    )
    op.add_column("source", sa.Column("first_crawl_run_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_source_first_crawl_run_id_run"),
        "source",
        "run",
        ["first_crawl_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.execute(
        "INSERT INTO company_size (company_id, team_size) "
        "SELECT id, team_size FROM company WHERE team_size IS NOT NULL"
    )
    op.execute(
        """
        UPDATE source SET first_crawl_run_id = COALESCE(
            (SELECT min(job.first_seen_run_id) FROM job WHERE job.source_id = source.id),
            (SELECT max(run.id) FROM run WHERE run.started_at <= source.last_crawled_at)
        )
        """
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_source_first_crawl_run_id_run"), "source", type_="foreignkey")
    op.drop_column("source", "first_crawl_run_id")
    op.drop_index("ix_company_size_company_id_observed_at", table_name="company_size")
    op.drop_table("company_size")
