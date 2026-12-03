"""Phase 2 schema: company details for startups; signal, outreach, command and digest_item.

- company: website, one_liner, hq_location, niche; review_status checked (unreviewed | confirmed).
- signal: one row per event, unique on (company_id, kind, dedupe_key).
- outreach: at most one open (not closed) row per company (partial unique index).
- command: reply commands, unique per Gmail message.
- digest_item: a digest line number -> job or company, unique per (run_id, number).
All timestamps are timestamptz.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_COMPANY_COLUMNS = (
    ("website", sa.Text()),
    ("one_liner", sa.Text()),
    ("hq_location", sa.String(length=200)),
    ("niche", sa.String(length=100)),
)


def upgrade() -> None:
    for name, type_ in _COMPANY_COLUMNS:
        op.add_column("company", sa.Column(name, type_, nullable=True))
    op.create_check_constraint(
        op.f("ck_company_review_status"), "company", "review_status IN ('unreviewed', 'confirmed')"
    )

    op.create_table(
        "signal",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("occurred_at", _TS, nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=300), nullable=False),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('new_batch', 'first_eng_post', 'team_growth', 'new_role', 'funding', 'launch')",
            name=op.f("ck_signal_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["company.id"], name=op.f("fk_signal_company_id_company"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_signal")),
        sa.UniqueConstraint(
            "company_id", "kind", "dedupe_key", name=op.f("uq_signal_company_id_kind_dedupe_key")
        ),
    )

    op.create_table(
        "outreach",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("gmail_draft_id", sa.String(length=100), nullable=True),
        sa.Column("brief_json", postgresql.JSONB(), nullable=True),
        sa.Column("drafted_at", _TS, nullable=True),
        sa.Column("followed_up_at", _TS, nullable=True),
        sa.Column("last_action_at", _TS, nullable=False),
        sa.Column("cool_off_until", _TS, nullable=True),
        sa.Column("created_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('suggested', 'drafted', 'sent', 'followed_up', 'replied', 'closed')",
            name=op.f("ck_outreach_status"),
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["company.id"], name=op.f("fk_outreach_company_id_company"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outreach")),
    )
    op.create_index(
        "uq_outreach_open_company",
        "outreach",
        ["company_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'closed'"),
    )

    op.create_table(
        "command",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("gmail_message_id", sa.String(length=100), nullable=False),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("parsed_json", postgresql.JSONB(), nullable=True),
        sa.Column("received_at", _TS, server_default=sa.func.now(), nullable=False),
        sa.Column("applied_at", _TS, nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_command")),
        sa.UniqueConstraint("gmail_message_id", name=op.f("uq_command_gmail_message_id")),
    )

    op.create_table(
        "digest_item",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("ref_id", sa.Integer(), nullable=False),
        sa.CheckConstraint("kind IN ('job', 'company')", name=op.f("ck_digest_item_kind")),
        sa.ForeignKeyConstraint(
            ["run_id"], ["run.id"], name=op.f("fk_digest_item_run_id_run"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_digest_item")),
        sa.UniqueConstraint("run_id", "number", name=op.f("uq_digest_item_run_id_number")),
    )


def downgrade() -> None:
    op.drop_table("digest_item")
    op.drop_table("command")
    op.drop_index("uq_outreach_open_company", table_name="outreach")
    op.drop_table("outreach")
    op.drop_table("signal")
    op.drop_constraint(op.f("ck_company_review_status"), "company", type_="check")
    for name, _ in reversed(_COMPANY_COLUMNS):
        op.drop_column("company", name)
