from collections import Counter
from pathlib import Path

import pytest

from jobagent.adapters import ADAPTERS
from jobagent.core.models import BoardDetectConfig, Platform, SourceStatus, Tier, YcDirectoryConfig
from jobagent.core.registry import (
    RegistryError,
    load_board_detect,
    load_registry,
    load_search_specs,
    load_yc_directory,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def entry(slug: str, platform: str = "greenhouse", tenant: str | None = None) -> str:
    return f"""
  - slug: {slug}
    name: {slug.title()}
    tier: T1
    india_presence: true
    europe_presence: false
    us_transfer_path: true
    sources:
      - platform: {platform}
        tenant: {tenant or slug}
"""


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "companies.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_valid_file_loads(tmp_path: Path) -> None:
    path = write(tmp_path, "companies:" + entry("stripe") + entry("plaid", "lever"))
    companies = load_registry(path)
    assert [c.slug for c in companies] == ["stripe", "plaid"]
    assert companies[1].sources[0].platform is Platform.LEVER


def test_company_without_sources_loads(tmp_path: Path) -> None:
    body = "companies:\n  - {slug: acme, name: Acme, tier: T1_STARTUP, india_presence: false,"
    body += " europe_presence: false, us_transfer_path: false}\n"
    assert load_registry(write(tmp_path, body))[0].sources == []


def test_duplicate_slug_fails(tmp_path: Path) -> None:
    path = write(tmp_path, "companies:" + entry("stripe") + entry("plaid") + entry("stripe", "lever"))
    with pytest.raises(RegistryError, match=r"duplicate slugs: stripe \(entries 1, 3\)"):
        load_registry(path)


def test_unknown_platform_fails(tmp_path: Path) -> None:
    path = write(tmp_path, "companies:" + entry("stripe") + entry("acme", "workday"))
    with pytest.raises(RegistryError, match=r"entry 2 \(acme\): sources\.0\.platform") as exc_info:
        load_registry(path)
    assert "greenhouse" in str(exc_info.value)  # lists the allowed platforms


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("", "top-level 'companies:' list"),
        ("- slug: stripe\n", "top-level 'companies:' list"),
        ("companies: stripe\n", "top-level 'companies:' list"),
        ("companies: [\n", "invalid YAML"),
        ("companies:\n  - slug: stripe\n", r"entry 1 \(stripe\): name: Field required"),
        ("companies:\n  - just-a-string\n", "entry 1: entry: Input should be"),
    ],
)
def test_malformed_files_fail(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(RegistryError, match=message):
        load_registry(write(tmp_path, body))


def test_missing_file_fails(tmp_path: Path) -> None:
    with pytest.raises(RegistryError, match="file not found"):
        load_registry(tmp_path / "nope.yaml")


def test_committed_registry_is_valid() -> None:
    companies = {c.slug: c for c in load_registry(REPO_ROOT / "companies.yaml")}
    assert len(companies) == 52
    assert {"microsoft", "amazon", "stripe", "palantir", "openai", "databricks", "razorpay"} <= set(companies)
    assert all(c.tier is Tier.T1 for c in companies.values())  # Rahul's list, 26 Dec 2026
    assert companies["palantir"].sources[0].platform is Platform.LEVER
    assert companies["openai"].sources[0].platform is Platform.ASHBY
    microsoft = companies["microsoft"].sources[0]
    assert microsoft.platform is Platform.EIGHTFOLD
    assert microsoft.status is SourceStatus.BLOCKED  # 429 + HTML + Set-Cookie, see companies.yaml
    assert microsoft.blocked_reason
    assert microsoft.extra["host"] == "apply.careers.microsoft.com"
    assert companies["microsoft"].active_sources == []
    assert companies["amazon"].sources[0].tenant == "amazon.jobs"
    assert companies["amazon"].sources[0].extra == {
        "categories": ["software-development", "machine-learning-science"]
    }
    assert companies["amazon"].sources[0].timeout_seconds == 600
    assert companies["stripe"].sources[0].timeout_seconds is None  # the crawl default
    assert companies["stripe"].india_presence is False
    assert companies["stripe"].europe_presence is True


def test_every_committed_board_can_be_read_and_is_listed_once() -> None:
    companies = load_registry(REPO_ROOT / "companies.yaml")
    sources = [s for c in companies for s in c.sources]
    assert all(s.platform in ADAPTERS for s in sources if s.status is not SourceStatus.BLOCKED)
    boards = Counter((s.platform, s.tenant.casefold()) for s in sources)
    assert [board for board, n in boards.items() if n > 1] == []
    assert [c.slug for c in companies if not c.sources] == []


# --- per-tier search scope --------------------------------------------------------

SEARCH = """
search:
  T1:
    countries: [in, IE]
    max_pages: 3
  T1_STARTUP:
    countries: []
  OTHER:
    countries: [IN]
"""


def test_search_specs_per_tier(tmp_path: Path) -> None:
    specs = load_search_specs(write(tmp_path, SEARCH))
    assert specs[Tier.T1].countries == ["IN", "IE"]  # upper-cased
    assert specs[Tier.T1].max_pages == 3
    assert specs[Tier.T1].keywords == []  # default: titles are filtered locally
    assert specs[Tier.T1_STARTUP].countries == []
    assert specs[Tier.OTHER].max_pages == 5  # SearchSpec default


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("companies: []\n", "top-level 'search:' mapping"),
        ("search:\n  T1:\n    countries: [IN]\n", r"search\.T1_STARTUP: missing"),
        (SEARCH + "  GOLD:\n    countries: [IN]\n", r"unknown tiers \['GOLD'\]"),
        (SEARCH.replace("[in, IE]", "[India]"), r"search\.T1: countries: Value error, not an ISO-2"),
        (SEARCH.replace("max_pages: 3", "max_pages: 0"), r"search\.T1: max_pages"),
        (SEARCH.replace("max_pages: 3", "pages: 3"), r"search\.T1: pages: Extra inputs"),
    ],
)
def test_bad_search_block_fails(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(RegistryError, match=message):
        load_search_specs(write(tmp_path, body))


def test_committed_search_scope() -> None:
    specs = load_search_specs(REPO_ROOT / "companies.yaml")
    assert specs[Tier.T1].countries == ["IN", "IE", "GB", "NL", "DE", "CH", "PL", "SE", "DK"]
    assert specs[Tier.T1].keywords == []
    assert specs[Tier.OTHER].countries == ["IN"]


# --- directories.yc ----------------------------------------------------------------------------


def test_committed_yc_directory_config() -> None:
    config = load_yc_directory(REPO_ROOT / "companies.yaml")
    assert config is not None
    assert (config.cadence_hours, config.batch_years, config.team_size) == (24, 4, (10, 500))
    assert config.newest_batches == 2
    assert (config.newest_rules.any_size, config.newest_rules.hiring_required) == (True, False)


@pytest.mark.parametrize("body", ["companies: []\n", "directories:\n  yc:\ncompanies: []\n"])
def test_yc_directory_absent_is_off(tmp_path: Path, body: str) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text(body)
    assert load_yc_directory(path) is None


def test_yc_directory_defaults(tmp_path: Path) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text("directories:\n  yc: {}\n")
    assert load_yc_directory(path) == YcDirectoryConfig()


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("directories: [yc]\n", "must be a mapping"),
        ("directories:\n  wellfound: {}\n", "unknown entries"),
        ("directories:\n  yc: {team_size: [500, 10]}\n", "team_size"),
        ("directories:\n  yc: {cadence_hours: 0}\n", "cadence_hours"),
        ("directories:\n  yc: {newest_batches: -1}\n", "newest_batches"),
        ("directories:\n  yc: {newest_rules: {any_size: maybe}}\n", "newest_rules.any_size"),
        ("directories:\n  yc: {batch_year: 4}\n", "batch_year"),
    ],
)
def test_bad_yc_directory_fails(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text(body)
    with pytest.raises(RegistryError, match=message):
        load_yc_directory(path)


# --- board_detect ------------------------------------------------------------------------------


def test_committed_board_detect_config() -> None:
    assert load_board_detect(REPO_ROOT / "companies.yaml") == BoardDetectConfig(per_day=50, retry_days=30)


def test_board_detect_absent_is_off_and_empty_uses_defaults(tmp_path: Path) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text("companies: []\n")
    assert load_board_detect(path) is None
    path.write_text("board_detect: {}\n")
    assert load_board_detect(path) == BoardDetectConfig()


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("board_detect: [50]\n", "must be a mapping"),
        ("board_detect: {per_day: -1}\n", "per_day"),
        ("board_detect: {retry_days: 0}\n", "retry_days"),
        ("board_detect: {per_week: 5}\n", "per_week"),
    ],
)
def test_bad_board_detect_fails(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "companies.yaml"
    path.write_text(body)
    with pytest.raises(RegistryError, match=message):
        load_board_detect(path)
