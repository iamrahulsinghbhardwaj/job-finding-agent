"""Reply commands (Brick 30). Adds columns only.

- outreach.draft_requested_at: when I replied "draft N"; the row stays "suggested" until the research and
  draft agents (Bricks 31, 32) have done the work.
- command.reported_run_id: the run whose digest carried this reply's results. Reported counts only while that
  run is "sent" or "sending": after a failed send the results are shown again.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("outreach", sa.Column("draft_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("command", sa.Column("reported_run_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_command_reported_run_id_run"),
        "command",
        "run",
        ["reported_run_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_command_reported_run_id_run"), "command", type_="foreignkey")
    op.drop_column("command", "reported_run_id")
    op.drop_column("outreach", "draft_requested_at")
