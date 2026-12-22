"""Visa label of a job (HLD §7): one of LABELS, deterministic, from what the posting itself says.

First answer wins, in this order:
1. India among the job's countries -> "India-based". A Bengaluru role saying "must be authorized to
   work in India" is India-based, not No sponsorship.
2. The YC listing's visa field (YC adapter, Brick 27). "US citizen/visa only" is No sponsorship
   only for a US job (or one with no readable country); for a job only outside the US it says
   nothing, so the description decides (else Unknown).
3. Explicit phrases in the description, one sentence at a time:
   - "No sponsorship": a negated sponsorship ("we will not sponsor visas", "unable to sponsor",
     "no sponsorship", "sponsorship is not available", "without sponsorship"), or a work-authorization
     requirement ("must be authorized to work", "must have the right to work", "US work authorization").
     Checked first, so "visa sponsorship is not available" never reads as a sponsor.
   - "Sponsors visa": a sponsor word within VISA_WINDOW words of visa / H-1B / work permit /
     immigration ("visa sponsorship available", "we will sponsor your H-1B"). Without such a word
     nearby, "sponsor" is something else (conferences, health insurance, an executive sponsor), and
     relocation help alone says nothing about visas.
   - Both kinds in one posting: "Unknown" (never a guess).
4. A remote role whose location says anywhere / worldwide / global -> "Remote OK".
5. "Unknown". Never inferred from company size, or from a country alone (a US location says nothing).

Display only: never part of a job's identity, a filter or dedupe.
"""

import re
from collections.abc import Iterable

from jobagent.core.models import VisaLabel
from jobagent.pipeline.locations import parse_location

SPONSORS: VisaLabel = "Sponsors visa"
NO_SPONSORSHIP: VisaLabel = "No sponsorship"
REMOTE_OK: VisaLabel = "Remote OK"
INDIA_BASED: VisaLabel = "India-based"
UNKNOWN: VisaLabel = "Unknown"
LABELS = (SPONSORS, NO_SPONSORSHIP, REMOTE_OK, INDIA_BASED, UNKNOWN)

VISA_WINDOW = 8  # words between a sponsor word and a visa word for a positive

_SENTENCES = re.compile(r"[.!?;\n•]+|\s-\s")
_WORDS = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SPONSOR_WORD = re.compile(r"^sponsor(?:s|ed|ing|ship|ships)?$")
_VISA_WORDS = frozenset({"visa", "visas", "h-1b", "h1b", "h-1bs", "h1bs", "immigration"})
_NEGATION = re.compile(
    r"\b(?:no|not|unable to|cannot|can ?not|can't|won't|will not|does not|doesn't|do not|don't|"
    r"are not able to|is not able to|aren't able to|isn't able to)\b(?:\W+\w+){0,4}?\W+sponsor\w*"
    r"|\bsponsor\w*\W+(?:is|are)\W+not\b"
    r"|\bwithout\W+(?:\w+\W+){0,2}sponsor\w*"
)
_AUTHORIZATION = re.compile(
    r"\bmust\W+(?:be\W+)?(?:legally\W+)?authori[sz]ed\W+to\W+work"
    r"|\bmust\W+(?:already\W+)?have\W+(?:the\W+)?(?:legal\W+)?right\W+to\W+work"
    r"|\b(?:must|need\W+to|required\W+to)\W+(?:\w+\W+){0,2}(?:valid\W+)?work\W+authori[sz]ation"
    r"|\bwork\W+authori[sz]ation\W+(?:is\W+)?required"
    r"|\b(?:us|u\.s\.|usa|uk|eu)\W+work\W+authori[sz]ation"
)
_CITIZENS_ONLY = re.compile(r"\bcitizens?\b.*\bonly\b|\bonly\b.*\bcitizens?\b")
_ANYWHERE = re.compile(r"\b(?:anywhere|worldwide|global(?:ly)?)\b", re.IGNORECASE)


def visa_label(
    *,
    countries: Iterable[str],
    remote: bool,
    location_raw: str,
    description: str,
    yc_visa: str | None = None,
) -> VisaLabel:
    """The job's label (see the module docstring for the order)."""
    places = set(countries)
    if "IN" in places:
        return INDIA_BASED
    for found in (from_yc(yc_visa, places), from_description(description)):
        if found is not None:
            return found
    if remote and _ANYWHERE.search(location_raw):
        return REMOTE_OK
    return UNKNOWN


def stored_countries(country: str | None, location_raw: str) -> tuple[str, ...]:
    """A stored job's countries: from its location text, else its single stored country."""
    parsed = tuple(parse_location(location_raw).countries)
    return parsed or ((country,) if country else ())


def stored_label(
    *, country: str | None, location_raw: str, description: str | None, yc_visa: str | None
) -> VisaLabel:
    """The label of a stored job, from its stored fields (the same rules as visa_label)."""
    return visa_label(
        countries=stored_countries(country, location_raw),
        remote=parse_location(location_raw).remote,
        location_raw=location_raw,
        description=description or "",
        yc_visa=yc_visa,
    )


def from_yc(value: str | None, countries: Iterable[str] = ()) -> VisaLabel | None:
    """The YC listing's visa field: a negation is No sponsorship; any other sponsor word is Sponsors
    visa (the field is about visas, so no visa word is needed); anything else says nothing.

    A citizens-only value ("US citizen/visa only") is about US work authorization: No sponsorship
    for a job in the US or with no readable country; None for a job only outside the US (the US rule
    says nothing about working in London or Berlin, so the description decides, else Unknown)."""
    text = " ".join((value or "").lower().split())
    if not text:
        return None
    if citizens_only(text):
        places = set(countries)
        return None if places and "US" not in places else NO_SPONSORSHIP
    if _NEGATION.search(text):
        return NO_SPONSORSHIP
    if re.search(r"\bsponsor\w*", text):
        return SPONSORS
    return None


def citizens_only(value: str | None) -> bool:
    """A citizens-only visa field ("US citizen/visa only", "Only US citizens")."""
    return bool(_CITIZENS_ONLY.search(" ".join((value or "").lower().split())))


def from_description(text: str) -> VisaLabel | None:
    """No sponsorship, Sponsors visa, Unknown (both said) or None (nothing said)."""
    found: set[VisaLabel] = set()
    for part in _SENTENCES.split(text.lower()):  # lines and bullets first: each is its own sentence
        sentence = " ".join(part.split())
        if _NEGATION.search(sentence) or _AUTHORIZATION.search(sentence):
            found.add(NO_SPONSORSHIP)
        elif _sponsor_near_visa(sentence):
            found.add(SPONSORS)
    if len(found) > 1:
        return UNKNOWN
    return next(iter(found), None)


def _sponsor_near_visa(sentence: str) -> bool:
    words = _WORDS.findall(sentence)
    visa = [i for i, w in enumerate(words) if w in _VISA_WORDS or _work_permit(words, i)]
    sponsor = [i for i, w in enumerate(words) if _SPONSOR_WORD.match(w)]
    return any(abs(s - v) <= VISA_WINDOW for s in sponsor for v in visa)


def _work_permit(words: list[str], i: int) -> bool:
    return words[i] == "work" and i + 1 < len(words) and words[i + 1] in ("permit", "permits")
