"""The GitHub Actions files, read as YAML: triggers, safety rules, and that every setting is wired."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from jobagent.core.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
NOT_SECRET = {
    "RANK_MODEL",
    "PROFILE_MODEL",
    "RANK_TOKEN_BUDGET",
    "SUGGEST_TOKEN_BUDGET",
    "SUGGEST_ENABLED",
    "COMMANDS_ENABLED",
}  # repo variables, not secrets
TIMER_ONLY = {"HEALTHCHECK_URL"}  # passed only on Logic App (trigger=timer) runs


def load(name: str) -> dict[Any, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    return workflow.get("on") or workflow[True]  # YAML 1.1 reads the bare key `on` as True


def steps(workflow: dict[Any, Any]) -> list[dict[str, Any]]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


ALL = sorted(p.name for p in WORKFLOWS.glob("*.yml"))


def test_the_two_workflows_exist() -> None:
    assert ALL == ["ci.yml", "run.yml"]  # no keepalive: with no scheduled workflow, nothing can be paused


# --- run.yml -----------------------------------------------------------------------------------


def test_run_has_no_github_schedule_only_dispatch() -> None:
    # The Azure Logic App is the only automatic trigger. A GitHub cron would be late or dropped, and
    # its runs would ping the health check and hide a dead Logic App.
    assert set(triggers(load("run.yml"))) == {"workflow_dispatch"}


def test_manual_mode_defaults_to_dry_run() -> None:
    mode = triggers(load("run.yml"))["workflow_dispatch"]["inputs"]["mode"]
    assert mode["type"] == "choice"
    assert mode["options"] == ["dry-run", "send"]
    assert mode["default"] == "dry-run"


def test_trigger_input_tells_the_logic_app_timer_from_a_manual_run() -> None:
    trigger = triggers(load("run.yml"))["workflow_dispatch"]["inputs"]["trigger"]
    assert trigger["type"] == "choice"
    assert trigger["options"] == ["manual", "timer"]
    assert trigger["default"] == "manual"  # a run by hand from the Actions page is manual


def test_mode_comes_from_the_input() -> None:
    env = load("run.yml")["jobs"]["run"]["env"]
    assert env["MODE"] == "${{ inputs.mode }}"  # the Logic App sends mode=send; by hand defaults to dry-run
    [run_step] = [s for s in steps(load("run.yml")) if s.get("name") == "Run"]
    script = run_step["run"]
    assert '[ "$MODE" = "send" ]' in script
    assert "jobagent.jobs.run --dry-run" in script.split("else", 1)[1]  # anything but "send" is a dry run


def test_timer_runs_are_gated_on_jobagent_enabled() -> None:
    job = load("run.yml")["jobs"]["run"]
    assert job["if"] == "inputs.trigger != 'timer' || vars.JOBAGENT_ENABLED == 'true'"
    # manual runs always run; JOBAGENT_ENABLED=false stops the Logic App's runs


def test_runs_never_overlap_and_are_never_cancelled_mid_send() -> None:
    workflow = load("run.yml")
    assert workflow["concurrency"] == {"group": "jobagent-run", "cancel-in-progress": False}
    assert workflow["jobs"]["run"]["timeout-minutes"] == 20


def test_run_migrates_before_running() -> None:
    commands = [s.get("run", "") for s in steps(load("run.yml"))]
    migrate = next(i for i, c in enumerate(commands) if "alembic upgrade head" in c)
    run = next(i for i, c in enumerate(commands) if "jobagent.jobs.run" in c)
    assert migrate < run


def test_every_setting_is_wired_into_the_run() -> None:
    env = load("run.yml")["jobs"]["run"]["env"]
    names = {name.upper() for name in Settings.model_fields}
    assert names <= set(env), f"not passed to the run: {sorted(names - set(env))}"
    for name in names - TIMER_ONLY:
        source = "vars" if name in NOT_SECRET else "secrets"
        assert env[name] == f"${{{{ {source}.{name} }}}}"


def test_healthcheck_url_reaches_timer_runs_only() -> None:
    env = load("run.yml")["jobs"]["run"]["env"]
    condition = "inputs.trigger == 'timer'"
    assert env["HEALTHCHECK_URL"] == f"${{{{ {condition} && secrets.HEALTHCHECK_URL || '' }}}}"
    assert "manual" not in condition  # trigger defaults to manual: a run by hand gets "" and never pings
    assert "schedule" not in condition


def test_no_artifact_upload_in_the_run() -> None:
    text = (WORKFLOWS / "run.yml").read_text()
    assert "upload-artifact" not in text
    code = [line.split("#", 1)[0] for line in text.splitlines()]  # comments may mention it
    assert not any("out/" in line for line in code)


def test_the_tiktoken_table_is_cached() -> None:
    [cache] = [s for s in steps(load("run.yml")) if "actions/cache@" in s.get("uses", "")]
    assert cache["with"]["path"] == ".cache/tiktoken"


# --- ci.yml ------------------------------------------------------------------------------------


def test_ci_runs_on_pull_requests_and_pushes_to_main() -> None:
    on = triggers(load("ci.yml"))
    assert "pull_request" in on
    assert on["push"] == {"branches": ["main"]}


def test_ci_checks_lint_types_and_tests_without_secrets() -> None:
    text = (WORKFLOWS / "ci.yml").read_text()
    for command in ("ruff check", "ruff format --check", "pyright", "pytest"):
        assert command in text
    assert "secrets." not in text  # safe for pull requests from forks; DB tests skip


# --- rules for every workflow --------------------------------------------------------------------


@pytest.mark.parametrize("name", ALL)
def test_actions_are_pinned_to_full_commit_shas(name: str) -> None:
    for step in steps(load(name)):
        if "uses" in step:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]


@pytest.mark.parametrize("name", ALL)
def test_permissions_are_explicit_and_minimal(name: str) -> None:
    permissions = load(name)["permissions"]
    assert set(permissions.values()) <= {"read", "write"}
    assert permissions == {"contents": "read"}


@pytest.mark.parametrize("name", ALL)
def test_secrets_and_inputs_never_reach_a_shell_line(name: str) -> None:
    for step in steps(load(name)):
        script = step.get("run", "")
        assert "${{" not in script, f"expression inside a run script: {script!r}"  # env vars only
        assert not re.search(r"echo .*\$(DATABASE_URL|OPENAI|GMAIL|CV_BLOB|DIGEST_TO|HEALTHCHECK)", script)


@pytest.mark.parametrize("name", ALL)
def test_checkout_keeps_no_credentials(name: str) -> None:
    for step in steps(load(name)):
        if "actions/checkout@" in step.get("uses", ""):
            assert step["with"]["persist-credentials"] is False


# --- dependabot --------------------------------------------------------------------------------


def test_dependabot_updates_actions_and_uv_weekly() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    assert {(u["package-ecosystem"], u["schedule"]["interval"]) for u in config["updates"]} == {
        ("github-actions", "weekly"),
        ("uv", "weekly"),
    }
