"""Take-your-shot suggestions (Brick 28): an "expired" outreach status, the score on each
suggestion, and the per-company LLM fit cache.

- outreach.status gains "expired": a suggestion with no command after 14 days ends there, with a
  30-day cool-off. Like "closed" it ends the row, so the one-open-row index leaves it out.
- outreach.score_json: the suggestion's score parts, fit, why_you and angle (private; never logged).
- company_fit: one LLM fit per company (fit, why_you, angle), reused for 30 days unless the company
  gets a new signal (signal_watermark: its highest signal id when scored) or the profile changes.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_OLD = "status IN ('suggested', 'drafted', 'sent', 'followed_up', 'replied', 'closed')"
_NEW = "status IN ('suggested', 'drafted', 'sent', 'followed_up', 'replied', 'closed', 'expired')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_outreach_status"), "outreach", type_="check")
    op.create_check_constraint(op.f("ck_outreach_status"), "outreach", _NEW)
    op.drop_index("uq_outreach_open_company", table_name="outreach")
    op.create_index(
        "uq_outreach_open_company",
        "outreach",
        ["company_id"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('closed', 'expired')"),
    )
    op.add_column("outreach", sa.Column("score_json", postgresql.JSONB(), nullable=True))

    op.create_table(
        "company_fit",
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("effective_profile_hash", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("fit", sa.Integer(), nullable=False),
        sa.Column("why_you", sa.Text(), nullable=False),
        sa.Column("angle", sa.Text(), nullable=False),
        sa.Column("signal_watermark", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("scored_at", _TS, nullable=False),
        sa.CheckConstraint("fit BETWEEN 0 AND 100", name=op.f("ck_company_fit_fit")),
        sa.ForeignKeyConstraint(
            ["company_id"], ["company.id"], name=op.f("fk_company_fit_company_id_company"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("company_id", name=op.f("pk_company_fit")),
    )


def downgrade() -> None:
    op.drop_table("company_fit")
    op.drop_column("outreach", "score_json")
    op.execute("UPDATE outreach SET status = 'closed' WHERE status = 'expired'")
    op.drop_index("uq_outreach_open_company", table_name="outreach")
    op.create_index(
        "uq_outreach_open_company",
        "outreach",
        ["company_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'closed'"),
    )
    op.drop_constraint(op.f("ck_outreach_status"), "outreach", type_="check")
    op.create_check_constraint(op.f("ck_outreach_status"), "outreach", _OLD)
