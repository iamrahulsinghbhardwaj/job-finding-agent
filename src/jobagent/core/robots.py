"""What a public site allows: robots.txt rules, and whether a page is a bot challenge.

Used before fetching any page of a site the project does not have an API agreement with (the YC
directory, startup careers pages). A disallowed path is never fetched; a challenge page is a block.
"""

import re

ROBOT_NAME = "jobagent"  # the product token of PoliteClient's User-Agent
_CHALLENGE = ("challenge-platform", "cf-challenge", "captcha", "just a moment...")


def robots_allows(robots_txt: str, path: str, robot: str = ROBOT_NAME) -> bool:
    """Whether robots.txt lets `robot` fetch `path` (Google's rules: the most specific matching
    group, else "*"; the longest matching pattern wins, Allow on a tie; `*` and `$` supported)."""
    groups = _robot_groups(robots_txt)
    named = [rules for agents, rules in groups if any(a != "*" and a in robot.lower() for a in agents)]
    chosen = named or [rules for agents, rules in groups if "*" in agents]
    rules = [rule for group in chosen for rule in group]
    best: tuple[int, bool] | None = None  # (pattern length, allow)
    for allow, pattern in rules:
        if pattern and _robots_match(pattern, path):
            candidate = (len(pattern), allow)
            if best is None or candidate > best:
                best = candidate
    return True if best is None else best[1]


def _robot_groups(text: str) -> list[tuple[set[str], list[tuple[bool, str]]]]:
    groups: list[tuple[set[str], list[tuple[bool, str]]]] = []
    agents: set[str] = set()
    rules: list[tuple[bool, str]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if rules:  # a new group starts
                groups.append((agents, rules))
                agents, rules = set(), []
            agents.add(value.lower())
        elif key in ("allow", "disallow") and agents:
            rules.append((key == "allow", value))
    if agents:
        groups.append((agents, rules))
    return groups


def _robots_match(pattern: str, path: str) -> bool:
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in pattern.rstrip("$"))
    return re.match(regex + ("$" if pattern.endswith("$") else ""), path) is not None


def looks_like_challenge(html: str) -> bool:
    lower = html.lower()
    return any(marker in lower for marker in _CHALLENGE)
