"""The digest's footer: which profile the jobs were matched against, so an out-of-date CV is noticed.

"Matched against: <current title> at <company> · <top 3 domains> · CV updated <date> · check your CV"
Private: it goes into the email only, never into a log. Parts that are not known are left out.
"""

from datetime import date, datetime

from jobagent.pipeline.profile_schema import CandidateProfile, Role

TOP_DOMAINS = 3
CV_OLD_DAYS = 90


def footer_text(profile: CandidateProfile, cv_updated: datetime | None, today: date) -> str | None:
    """None when there is nothing to say."""
    parts: list[str] = []
    role = current_role(profile.roles)
    if role is not None:
        parts.append(f"{role.title} at {role.company}")
    if profile.domains:
        parts.append(", ".join(profile.domains[:TOP_DOMAINS]))
    if cv_updated is not None:
        updated = cv_updated.date()
        parts.append(f"CV updated {updated.day} {updated:%b %Y}")
        if (today - updated).days > CV_OLD_DAYS:
            parts.append("check your CV")
    return f"Matched against: {' · '.join(parts)}" if parts else None


def current_role(roles: list[Role]) -> Role | None:
    """The newest job still held, else the newest one (roles are newest first); internships do not count."""
    jobs = [r for r in roles if not r.is_internship]
    return next((r for r in jobs if r.end is None), jobs[0] if jobs else None)
