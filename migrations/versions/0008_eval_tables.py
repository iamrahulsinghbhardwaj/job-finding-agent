"""eval_label and eval_result: hand labels and eval runs for the ranking evals (evals/).

Labels are keyed by company slug + source job id (not job.id), so they survive a rebuilt database.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "eval_label",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_slug", sa.String(length=100), nullable=False),
        sa.Column("source_job_id", sa.String(length=200), nullable=False),
        sa.Column("label", sa.SmallInteger(), nullable=False),
        sa.Column("shown_as", sa.String(length=10), nullable=False),
        sa.Column("labelled_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("label IN (0, 1, 2)", name=op.f("ck_eval_label_label")),
        sa.CheckConstraint("shown_as IN ('ranked', 'rejected')", name=op.f("ck_eval_label_shown_as")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_eval_label")),
        sa.UniqueConstraint(
            "company_slug", "source_job_id", name=op.f("uq_eval_label_company_slug_source_job_id")
        ),
    )
    op.create_table(
        "eval_result",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("prompt_hash", sa.String(length=16), nullable=False),
        sa.Column("effective_profile_hash", sa.String(length=64), nullable=False),
        sa.Column("repeat", sa.Integer(), nullable=False),
        sa.Column("labelled", sa.Integer(), nullable=False),
        sa.Column("relevant", sa.Integer(), nullable=False),
        sa.Column("metrics", postgresql.JSONB(), nullable=False),
        sa.Column("rejected_labelled", sa.Integer(), nullable=False),
        sa.Column("rejected_would_apply", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(precision=10, scale=4), nullable=True),
        sa.CheckConstraint("kind IN ('eval', 'noise')", name=op.f("ck_eval_result_kind")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_eval_result")),
    )


def downgrade() -> None:
    op.drop_table("eval_result")
    op.drop_table("eval_label")
