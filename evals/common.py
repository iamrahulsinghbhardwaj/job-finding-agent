"""Shared by the eval CLIs: the companies registry and the current profile."""

from pathlib import Path

from sqlalchemy.orm import Session

from jobagent.core.http import PoliteClient
from jobagent.core.models import Company
from jobagent.core.registry import load_registry
from jobagent.core.settings import Settings
from jobagent.pipeline.profile import StoredProfile, get_profile, load_overrides

REGISTRY = Path(__file__).resolve().parents[1] / "companies.yaml"


class EvalError(Exception):
    """A reason the eval cannot run. Safe to print (no job, CV or secret content)."""


def companies(path: Path = REGISTRY) -> dict[str, Company]:
    return {company.slug: company for company in load_registry(path)}


async def current_profile(session: Session, settings: Settings, http: PoliteClient) -> StoredProfile:
    """The stored profile with the private overrides merged, exactly as a run ranks with it.
    Never builds one (no LLM call): run `python -m jobagent.jobs.profile` first."""
    url = settings.profile_overrides_sas_url
    overrides = await load_overrides(http, url.get_secret_value()) if url else None
    stored = get_profile(session, overrides=overrides)
    if stored is None:
        raise EvalError("no CV profile stored yet: run `uv run python -m jobagent.jobs.profile`")
    return stored
