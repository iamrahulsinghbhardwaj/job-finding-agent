"""Dump and restore helpers without a database: addresses, environments, names, and safe errors."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import make_url

from jobagent.pipeline import backup
from jobagent.pipeline.backup import BackupError, Dump

URL = "postgresql://owner:PRIVATE-pw@ep-x-1-pooler.eu.example.com/neondb?sslmode=require&channel_binding=require"
NOW = datetime(2026, 12, 27, 12, 30, tzinfo=UTC)
DIRECT = backup.direct_url(URL)


class FakeStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def put_new(self, name: str, data: bytes) -> None:
        assert name not in self.blobs
        self.blobs[name] = data

    def names(self, prefix: str) -> list[str]:
        return [n for n in self.blobs if n.startswith(prefix)]

    def get(self, name: str) -> bytes:
        return self.blobs[name]


def test_the_dump_goes_around_the_pooler() -> None:
    assert DIRECT.host == "ep-x-1.eu.example.com"
    assert backup.direct_url("postgresql://u@localhost:5433/db").host == "localhost"


def test_the_password_travels_in_the_environment_only() -> None:
    seen: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.update(kwargs, args=args)
        return subprocess.CompletedProcess(args, 0)

    backup.run_tool(["pg_dump", "--format=custom"], DIRECT, 5, run)
    assert "PRIVATE-pw" not in " ".join(seen["args"])
    assert seen["env"]["PGPASSWORD"] == "PRIVATE-pw"
    assert seen["env"]["PGSSLMODE"] == "require"
    assert seen["env"]["PGCHANNELBINDING"] == "require"
    assert seen["timeout"] == 5


def test_inherited_pg_variables_cannot_redirect_a_restore() -> None:
    inherited = {"PGHOST": "production.example.com", "PGPASSWORD": "x", "PGSERVICE": "prod", "PATH": "/bin"}
    env = backup.pg_env(make_url(backup.RESTORE_TARGET), inherited)
    pg = {k: v for k, v in env.items() if k.startswith("PG")}
    assert pg == {"PGHOST": "localhost", "PGPORT": "5432", "PGUSER": "postgres", "PGDATABASE": "restore_test"}
    assert env["PATH"] == "/bin"


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (subprocess.CompletedProcess([], 1, b"", b"PRIVATE host"), "pg_dump: exit code 1"),
        (subprocess.TimeoutExpired("PRIVATE", 5), "pg_dump: stopped after 5 s"),
        (FileNotFoundError("PRIVATE"), "pg_dump: FileNotFoundError"),
    ],
)
def test_a_failed_tool_never_shows_its_output(outcome: Any, message: str) -> None:
    def run(*_: Any, **__: Any) -> Any:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    with pytest.raises(BackupError) as caught:
        backup.run_tool(["/x/pg_dump"], DIRECT, 5, run)
    assert str(caught.value) == message


def test_the_newest_installed_tool_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "PG_ROOT", tmp_path)
    assert backup.tool("pg_dump") == "pg_dump"
    for version in ("9", "16", "18"):
        (tmp_path / version / "bin").mkdir(parents=True)
        (tmp_path / version / "bin" / "pg_dump").touch()
    assert backup.tool("pg_dump") == str(tmp_path / "18" / "bin" / "pg_dump")


def test_counts_are_uploaded_before_their_dump() -> None:
    store = FakeStore()
    backup.upload(store, Dump(b"data", {"job": 3}), NOW, monthly=True)
    assert list(store.blobs) == [
        "daily/2026-12-27T123000Z.json",
        "daily/2026-12-27T123000Z.dump",
        "monthly/2026-12-27T123000Z.json",
        "monthly/2026-12-27T123000Z.dump",
    ]
    assert json.loads(store.blobs["daily/2026-12-27T123000Z.json"])["counts"] == {"job": 3}


def test_a_pre_migration_copy_is_named_and_daily_only() -> None:
    store = FakeStore()
    backup.upload(store, Dump(b"data", {}), NOW, suffix="-pre-migration")
    assert set(store.blobs) == {
        "daily/2026-12-27T123000Z-pre-migration.json",
        "daily/2026-12-27T123000Z-pre-migration.dump",
    }


def test_the_newest_dump_is_chosen_by_time() -> None:
    names = [
        "daily/2026-12-27T123000Z.dump",
        "daily/2026-12-28T011500Z-pre-migration.dump",
        "daily/2026-12-28T123000Z.json",
        "daily/2026-12-26T123000Z.dump",
    ]
    assert backup.newest_dump(names) == "daily/2026-12-28T011500Z-pre-migration.dump"
    with pytest.raises(BackupError, match="no backup"):
        backup.newest_dump(["daily/2026-12-28T123000Z.json"])


def test_a_damaged_download_is_refused_before_it_is_restored(tmp_path: Path) -> None:
    store = FakeStore()
    backup.upload(store, Dump(b"data", {"job": 3}), NOW)
    store.blobs["daily/2026-12-27T123000Z.dump"] = b"dat"

    def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("must not run")

    with pytest.raises(BackupError, match="not the one that was saved"):
        backup.restore_and_compare(store, tmp_path, run=never)
