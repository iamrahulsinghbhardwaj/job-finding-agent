"""YC job listings (Brick 27): structured salary, the listing's visa text, and cross-source merges.

- job.salary_min / salary_max / salary_currency: a yearly range as the listing states it (YC
  salaryRange, Ashby compensation tiers, Lever salaryRange). Display only. Filled together or not at
  all, so a currency never sits next to another posting's numbers.
- job.visa_text: the listing's own visa field (YC); pipeline/visa reads it.
- job.merged_into_id: set on a YC job that duplicates a company board's job (same company, canonical
  title and country): the board job is the one kept, shown and emailed; the YC row is closed.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job", sa.Column("salary_min", sa.Integer(), nullable=True))
    op.add_column("job", sa.Column("salary_max", sa.Integer(), nullable=True))
    op.add_column("job", sa.Column("salary_currency", sa.String(length=3), nullable=True))
    op.add_column("job", sa.Column("visa_text", sa.String(length=200), nullable=True))
    op.add_column("job", sa.Column("merged_into_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_job_merged_into_id_job"), "job", "job", ["merged_into_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index("ix_job_merged_into_id", "job", ["merged_into_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_job_merged_into_id", table_name="job")
    op.drop_constraint(op.f("fk_job_merged_into_id_job"), "job", type_="foreignkey")
    for column in ("merged_into_id", "visa_text", "salary_currency", "salary_max", "salary_min"):
        op.drop_column("job", column)
