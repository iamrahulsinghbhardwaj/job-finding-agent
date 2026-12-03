"""Shared setup for the Phase 2 store tests."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from jobagent.core.models import Tier
from jobagent.db import repo

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def startup(session: Session, slug: str = "acme", *, source: str = "yc") -> int:
    """A company found by the agent: confirmed T1_STARTUP from YC, unreviewed otherwise."""
    return repo.add_discovered_company(
        session, slug=slug, name=slug.title(), source_list=source, suggested_tier=Tier.T1_STARTUP
    )
