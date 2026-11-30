"""In-memory jobs and companies for the eval tests, plus a fake ranker client (no network)."""

import re
from datetime import UTC, datetime
from typing import Any

from pydantic import HttpUrl

from evals.store import StoredJob
from jobagent.core import models as core
from jobagent.core.models import RawJob
from jobagent.pipeline.normalize import normalize
from jobagent.pipeline.profile_schema import CandidateProfile
from jobagent.pipeline.rank import RankResult, fit_for
from tests.llm_fakes import completion

PROFILE = CandidateProfile(
    years_experience=4,
    seniority="mid",
    primary_stack=["Go"],
    secondary_skills=[],
    domains=[],
    notable_projects=[],
    target_titles=["Backend Engineer"],
    roles=[],
)
HASH = "e" * 64


def company(slug: str = "acme", tier: core.Tier = core.Tier.T1) -> core.Company:
    return core.Company(
        slug=slug,
        name=slug.title(),
        tier=tier,
        india_presence=True,
        europe_presence=True,
        us_transfer_path=True,
        sources=[core.SourceConfig(platform=core.Platform.GREENHOUSE, tenant=slug)],
    )


def stored(
    job_id: str,
    *,
    slug: str = "acme",
    title: str = "Senior Backend Engineer",
    location: str = "Bengaluru, India",
    text: str = "",
    db_id: int | None = None,
) -> StoredJob:
    raw = RawJob(
        source_job_id=job_id,
        company_slug=slug,
        title=title,
        location_raw=location,
        url=HttpUrl(f"https://example.com/{slug}/{job_id}"),
        posted_at=datetime(2026, 11, 20, tzinfo=UTC),
        raw={},
        has_description=bool(text),
        description_text=text,
    )
    return StoredJob(
        db_id if db_id is not None else (int(job_id) if job_id.isdigit() else 0),
        normalize(raw, source=f"greenhouse:{slug}"),
        "greenhouse",
        slug,
    )


class ScoringClient:
    """Fake OpenAI: the score is the number after "SCORE=" in the posting, plus `jitter` in every
    second round of `round_size` calls (one round = one ranking of all jobs), so two identical
    rankings disagree. Counts calls."""

    _SCORE = re.compile(r"SCORE=(\d+)")

    def __init__(self, jitter: int = 0, round_size: int = 1) -> None:
        self.jitter = jitter
        self.round_size = round_size
        self.calls = 0
        self.chat = type("Chat", (), {"completions": type("C", (), {"parse": self._parse})()})()

    async def _parse(self, **kwargs: Any) -> Any:
        self.calls += 1
        match = self._SCORE.search(kwargs["messages"][-1]["content"])
        value = int(match.group(1)) if match else 50
        second_round = (self.calls - 1) // self.round_size % 2 == 1
        value = max(0, min(100, value + (self.jitter if second_round else 0)))
        return completion(RankResult(score=value, fit=fit_for(value), reason="Fits."))
