"""The footer line: the current role, top 3 domains and the CV's date, each left out when unknown."""

from datetime import UTC, date, datetime, timedelta

import pytest

from jobagent.digest.footer import footer_text
from jobagent.pipeline.profile_schema import CandidateProfile, Role

TODAY = date(2026, 12, 25)
UPDATED = datetime(2026, 11, 3, 8, 30, tzinfo=UTC)


def role(title: str, end: str | None = None, *, intern: bool = False) -> Role:
    return Role(title=title, company="Examplecorp", start="2022-01", end=end, is_internship=intern)


def profile(roles: list[Role], domains: list[str]) -> CandidateProfile:
    return CandidateProfile(
        years_experience=4,
        seniority="mid",
        primary_stack=[],
        secondary_skills=[],
        domains=domains,
        notable_projects=[],
        target_titles=[],
        roles=roles,
    )


FULL = profile([role("Engineer II"), role("Engineer", "2021-12")], ["maps", "logistics", "billing", "games"])


def test_with_a_cv_date() -> None:
    assert footer_text(FULL, UPDATED, TODAY) == (
        "Matched against: Engineer II at Examplecorp · maps, logistics, billing · CV updated 3 Nov 2026"
    )


def test_without_a_cv_date() -> None:
    text = footer_text(FULL, None, TODAY)
    assert text == "Matched against: Engineer II at Examplecorp · maps, logistics, billing"


@pytest.mark.parametrize(("days", "nag"), [(90, False), (91, True)])
def test_check_your_cv_only_over_90_days(days: int, nag: bool) -> None:
    updated = datetime(2026, 12, 25, 12, tzinfo=UTC) - timedelta(days=days)
    assert (footer_text(FULL, updated, TODAY) or "").endswith(" · check your CV") is nag


def test_the_current_job_wins_over_an_internship_and_past_jobs() -> None:
    roles = [role("Intern", intern=True), role("Past", "2024-01"), role("Current")]
    assert "Current at" in (footer_text(profile(roles, []), None, TODAY) or "")
    assert "Past at" in (footer_text(profile(roles[:2], []), None, TODAY) or "")


def test_nothing_known_is_no_footer() -> None:
    assert footer_text(profile([], []), None, TODAY) is None
