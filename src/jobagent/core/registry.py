"""Load and validate the company registry (companies.yaml): companies, per-tier search scope, and the
company directories (YC) that add Tier 1 Startups."""

from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from jobagent.core.models import BoardDetectConfig, Company, SearchSpec, Tier, YcDirectoryConfig


class RegistryError(ValueError):
    """The registry file is missing, malformed or inconsistent."""


def load_registry(path: Path) -> list[Company]:
    """Parse `path` into validated companies. Raises RegistryError on any problem."""
    entries = _read_entries(path)
    companies = [_parse_entry(i, entry, path) for i, entry in enumerate(entries, start=1)]
    _check_unique_slugs(companies, path)
    return companies


def load_search_specs(path: Path) -> dict[Tier, SearchSpec]:
    """Parse the top-level `search:` block: one SearchSpec (countries, keywords, max_pages) per tier.

    Every tier must be present, so a run never falls back to a silent default scope.
    """
    block = _read_yaml(path).get("search")
    if not isinstance(block, dict):
        raise RegistryError(f"{path}: expected a top-level 'search:' mapping of tier -> scope")
    unknown = set(block) - {tier.value for tier in Tier}
    if unknown:
        raise RegistryError(f"{path}: search: unknown tiers {sorted(map(str, unknown))}")
    specs: dict[Tier, SearchSpec] = {}
    for tier in Tier:
        entry = block.get(tier.value)
        if not isinstance(entry, dict):
            raise RegistryError(f"{path}: search.{tier.value}: missing (every tier needs a scope)")
        try:
            specs[tier] = SearchSpec.model_validate({"keywords": [], **entry})
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
            raise RegistryError(f"{path}: search.{tier.value}: {problems}") from None
    return specs


def load_yc_directory(path: Path) -> YcDirectoryConfig | None:
    """Parse `directories.yc`; None when the block is absent (YC ingestion is then off)."""
    directories = _read_yaml(path).get("directories")
    if directories is None:
        return None
    if not isinstance(directories, dict):
        raise RegistryError(f"{path}: 'directories:' must be a mapping")
    unknown = set(directories) - {"yc"}
    if unknown:
        raise RegistryError(f"{path}: directories: unknown entries {sorted(map(str, unknown))}")
    if directories.get("yc") is None:
        return None
    try:
        return YcDirectoryConfig.model_validate(directories["yc"])
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'yc'}: {e['msg']}" for e in exc.errors()
        )
        raise RegistryError(f"{path}: directories.yc: {problems}") from None


def load_board_detect(path: Path) -> BoardDetectConfig | None:
    """Parse `board_detect`; None when the block is absent (board detection is then off)."""
    block = _read_yaml(path).get("board_detect")
    if block is None:
        return None
    if not isinstance(block, dict):
        raise RegistryError(f"{path}: 'board_detect:' must be a mapping")
    try:
        return BoardDetectConfig.model_validate(block)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'board_detect'}: {e['msg']}" for e in exc.errors()
        )
        raise RegistryError(f"{path}: board_detect: {problems}") from None


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RegistryError(f"{path}: file not found") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RegistryError(f"{path}: invalid YAML: {exc}") from None
    return data if isinstance(data, dict) else {}  # callers report the missing top-level key


def _read_entries(path: Path) -> list[Any]:
    data = _read_yaml(path)
    if not isinstance(data.get("companies"), list):
        raise RegistryError(f"{path}: expected a top-level 'companies:' list")
    return data["companies"]


def _parse_entry(index: int, entry: Any, path: Path) -> Company:
    label = f"entry {index}"
    if isinstance(entry, dict) and isinstance(entry.get("slug"), str):
        label += f" ({entry['slug']})"
    try:
        return Company.model_validate(entry)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'entry'}: {err['msg']}" for err in exc.errors()
        )
        raise RegistryError(f"{path}: {label}: {problems}") from None


def _check_unique_slugs(companies: list[Company], path: Path) -> None:
    positions: defaultdict[str, list[int]] = defaultdict(list)
    for i, company in enumerate(companies, start=1):
        positions[company.slug].append(i)
    duplicates = {slug: idx for slug, idx in positions.items() if len(idx) > 1}
    if duplicates:
        listed = ", ".join(f"{slug} (entries {', '.join(map(str, idx))})" for slug, idx in duplicates.items())
        raise RegistryError(f"{path}: duplicate slugs: {listed}")
