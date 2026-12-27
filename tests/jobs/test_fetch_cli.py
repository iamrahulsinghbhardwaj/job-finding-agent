import json
from pathlib import Path

import httpx
import pytest
import respx

from jobagent.jobs.fetch import main

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = str(REPO_ROOT / "companies.yaml")
LIST_URL = "https://boards-api.greenhouse.io/v1/boards/stripe/jobs"
LEVER_URL = "https://api.lever.co/v0/postings/palantir"
FIXTURES = REPO_ROOT / "tests/fixtures"
BOARD = json.loads((FIXTURES / "greenhouse_stripe.json").read_text(encoding="utf-8"))
LEVER_BOARD = json.loads((FIXTURES / "lever_palantir.json").read_text(encoding="utf-8"))
ASHBY_URL = "https://api.ashbyhq.com/posting-api/job-board/openai"
ASHBY_BOARD = json.loads((FIXTURES / "ashby_openai.json").read_text(encoding="utf-8"))
AMAZON_URL = "https://www.amazon.jobs/en/search.json"
AMAZON_PAGE = json.loads((FIXTURES / "amazon_india_sde.json").read_text(encoding="utf-8"))


@respx.mock
def test_prints_limited_rows(capsys: pytest.CaptureFixture[str]) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, json=BOARD))
    assert main(["--company", "stripe", "--limit", "3", "--path", REGISTRY]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "Integration Engineer | London | https://stripe.com/jobs/search?gh_jid=8337955"
    assert len([line for line in lines if " | " in line]) == 3
    assert lines[-1] == "3 jobs, 0 unknown location (0.0%)"


@respx.mock
def test_blocked_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(403))
    assert main(["--company", "stripe", "--path", REGISTRY]) == 1
    assert "Blocked" in capsys.readouterr().err


def test_unknown_company_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--company", "nope", "--path", REGISTRY]) == 1
    known = capsys.readouterr().err.split("Known: ")[1].strip().split(", ")
    assert {"amazon", "microsoft", "openai", "palantir", "stripe"} <= set(known)


def test_platform_without_adapter_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    registry = tmp_path / "companies.yaml"
    registry.write_text(
        "companies:\n  - {slug: acme, name: Acme, tier: OTHER, india_presence: true, europe_presence: false,"
        " us_transfer_path: false, sources: [{platform: custom, tenant: acme.com}]}\n"
    )
    assert main(["--company", "acme", "--path", str(registry)]) == 1
    assert "no adapter for platform 'custom'" in capsys.readouterr().err


@respx.mock
def test_amazon_with_country_and_keywords(capsys: pytest.CaptureFixture[str]) -> None:
    route = respx.get(AMAZON_URL).mock(return_value=httpx.Response(200, json=AMAZON_PAGE))
    args = ["--company", "amazon", "--country", "IN", "--keywords", "Software Development Engineer"]
    assert main([*args, "--limit", "2", "--path", REGISTRY]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == (
        "Software Dev Engineer II, Amazon, Selection Monitoring | Bengaluru, Karnataka, IND | "
        "https://www.amazon.jobs/en/jobs/10611406/software-dev-engineer-ii-amazon-selection-monitoring"
    )
    assert lines[-1] == "2 jobs, 0 unknown location (0.0%)"
    params = dict(route.calls.last.request.url.params.multi_items())
    assert params["normalized_country_code[]"] == "IND"
    assert params["base_query"] == "Software Development Engineer"


def test_amazon_without_country_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--company", "amazon", "--path", REGISTRY]) == 1
    assert "need at least one country" in capsys.readouterr().err


def test_bad_country_code_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--company", "amazon", "--country", "India", "--path", REGISTRY]) == 1
    assert "Bad search options" in capsys.readouterr().err


@respx.mock(assert_all_called=False)
def test_blocked_source_is_skipped_without_any_request(capsys: pytest.CaptureFixture[str]) -> None:
    # respx.mock blocks all unmocked HTTP, so any request to Microsoft would fail this test.
    assert main(["--company", "microsoft", "--path", REGISTRY]) == 0
    out = capsys.readouterr().out
    assert "Skipping blocked source eightfold (microsoft): 429 + HTML + Set-Cookie" in out
    assert out.strip().endswith("0 jobs, 0 unknown location (0.0%)")
    assert len(respx.calls) == 0


def test_limit_must_be_positive() -> None:
    with pytest.raises(SystemExit):
        main(["--company", "stripe", "--limit", "0", "--path", REGISTRY])


@respx.mock
def test_lever_company_works(capsys: pytest.CaptureFixture[str]) -> None:
    respx.get(LEVER_URL).mock(return_value=httpx.Response(200, json=LEVER_BOARD))
    assert main(["--company", "palantir", "--limit", "2", "--path", REGISTRY]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == (
        "Security Systems Engineer | Seattle, WA | "
        "https://jobs.lever.co/palantir/98c244fc-444b-43ba-b152-30227191170b"
    )
    assert lines[-1] == "2 jobs, 0 unknown location (0.0%)"


@respx.mock
def test_ashby_company_works(capsys: pytest.CaptureFixture[str]) -> None:
    respx.get(ASHBY_URL).mock(return_value=httpx.Response(200, json=ASHBY_BOARD))
    assert main(["--company", "openai", "--limit", "2", "--path", REGISTRY]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == (
        "Forward Deployed Engineer (FDE), Cyber - London | London, UK | "
        "https://jobs.ashbyhq.com/openai/83b21911-d467-44ab-af3b-c0b898488ab4"
    )
    assert lines[-1] == "2 jobs, 0 unknown location (0.0%)"


def test_fetch_refuses_to_run_in_ci(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CI", "true")
    assert main(["--company", "stripe"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "run it locally, not in CI" in captured.err
