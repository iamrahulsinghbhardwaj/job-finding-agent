"""Company-name matching shared by board detection and the startup board crawl."""

import re
from collections.abc import Iterable

MIN_MATCH = 3  # shorter forms ("ai", "x") match too much
_NORMAL = re.compile(r"[^a-z0-9]")


def normalize(text: str) -> str:
    """Lower case, letters and digits only: "Acme, Inc." -> "acmeinc"."""
    return _NORMAL.sub("", text.lower())


def resembles(text: str | None, keys: Iterable[str]) -> bool:
    """Equal, or one contains the other, after normalizing (at least MIN_MATCH characters each)."""
    value = normalize(text or "")
    if len(value) < MIN_MATCH:
        return False
    return any(value == key or value in key or key in value for key in keys)
