"""The suggester's prompt hash on each cached fit (fix-suggest-scoring).

company_fit.prompt_hash: a short hash of the rubric, the company-block layout and the output schema
the fit was made with (pipeline/suggest.PROMPT_HASH). A cached fit with another hash is stale, so
changing the prompt re-scores companies. Existing rows get '' and are therefore all stale.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "company_fit",
        sa.Column("prompt_hash", sa.String(length=16), server_default=sa.text("''"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("company_fit", "prompt_hash")
