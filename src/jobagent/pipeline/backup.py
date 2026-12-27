"""Dump the database with Postgres's own tools, and restore a dump to prove that it works.

The row counts are read in the SAME snapshot as the dump, so they match it exactly even while a run writes.
The dump goes around Neon's connection pooler (Neon's advice for pg_dump). Connection details reach the tools
through environment variables, never the command line, and their output is never shown: it can quote names
and hosts. BackupError messages are safe for public logs.
"""

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import URL, make_url

from jobagent.core.clock import aware
from jobagent.db.session import to_sqlalchemy_url

MIN_BYTES = 1024 * 1024  # 27 Dec 2026: 3.5 MB. Much less means that something is missing
NIGHTLY_TIMEOUT = 600
PRE_MIGRATION_TIMEOUT = 360  # inside the run's 20 minutes
DAILY = "daily/"
MONTHLY = "monthly/"
PG_ROOT = Path("/usr/lib/postgresql")  # Ubuntu: one folder per major version
# The restore test's throwaway Postgres on the runner. Fixed here on purpose: never read from settings.
RESTORE_TARGET = "postgresql+psycopg://postgres@localhost:5432/restore_test"

_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{6}Z")
Run = Callable[..., "subprocess.CompletedProcess[bytes]"]


class Store(Protocol):
    """core/azure_blob.BlobStore, or a fake."""

    def put_new(self, name: str, data: bytes) -> None: ...
    def names(self, prefix: str) -> list[str]: ...
    def get(self, name: str) -> bytes: ...


class BackupError(Exception):
    """The message is safe for public logs."""


@dataclass(frozen=True)
class Dump:
    data: bytes
    counts: Mapping[str, int]

    def manifest(self) -> bytes:
        """The .json beside the dump: rows per table, and what the file must be."""
        sha = hashlib.sha256(self.data).hexdigest()
        content = {"bytes": len(self.data), "sha256": sha, "counts": dict(self.counts)}
        return json.dumps(content, indent=1, sort_keys=True).encode()


def direct_url(url: str) -> URL:
    """The database's direct address: Neon's pooled host is the same name with "-pooler"."""
    parsed = make_url(to_sqlalchemy_url(url))
    first, dot, rest = (parsed.host or "").partition(".")
    return parsed.set(host=first.removesuffix("-pooler") + dot + rest)


def tool(name: str) -> str:
    """The newest installed version (the runner has several folders at times), else the one on PATH."""
    found = [p for p in PG_ROOT.glob(f"*/bin/{name}") if p.parent.parent.name.isdigit()]
    return str(max(found, key=lambda p: int(p.parent.parent.name))) if found else name


def pg_env(url: URL, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a Postgres tool: this database only, whatever PG* was set before."""
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if not k.startswith("PG")}
    values = {
        "PGHOST": url.host,
        "PGPORT": str(url.port) if url.port else None,
        "PGUSER": url.username,
        "PGPASSWORD": url.password,
        "PGDATABASE": url.database,
        "PGSSLMODE": url.query.get("sslmode"),
        "PGCHANNELBINDING": url.query.get("channel_binding"),
    }
    return env | {k: v for k, v in values.items() if isinstance(v, str)}


def run_tool(args: Sequence[str], url: URL, timeout: int, run: Run = subprocess.run) -> None:
    name = Path(args[0]).name
    try:
        done = run(args, env=pg_env(url), capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise BackupError(f"{name}: stopped after {timeout} s") from None
    except OSError as exc:
        raise BackupError(f"{name}: {type(exc).__name__}") from None
    if done.returncode:
        raise BackupError(f"{name}: exit code {done.returncode}")


def table_counts(conn: Connection, schema: str = "public") -> dict[str, int]:
    names = conn.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = :schema ORDER BY 1"), {"schema": schema}
    ).scalars()
    quote = conn.dialect.identifier_preparer.quote_identifier
    return {
        name: conn.execute(text(f"SELECT count(*) FROM {quote(schema)}.{quote(name)}")).scalar_one()
        for name in list(names)
    }


def dump(url: str, path: Path, timeout: int, run: Run = subprocess.run) -> Dump:
    """One read-only snapshot of the whole database, with its row counts."""
    target = direct_url(url)
    engine = create_engine(target, hide_parameters=True, isolation_level="REPEATABLE READ")
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))  # it waits for pg_dump
            snapshot = conn.execute(text("SELECT pg_export_snapshot()")).scalar_one()
            counts = table_counts(conn)
            args = [tool("pg_dump"), "--format=custom", "--no-owner", "--no-acl"]
            run_tool([*args, f"--snapshot={snapshot}", f"--file={path}"], target, timeout, run)
    finally:
        engine.dispose()
    data = path.read_bytes()
    if len(data) < MIN_BYTES:
        raise BackupError(f"the dump is too small ({len(data):,} bytes)")
    return Dump(data, counts)


def stamp(now: datetime) -> str:
    return f"{aware(now):%Y-%m-%dT%H%M%SZ}"


def upload(store: Store, made: Dump, now: datetime, *, suffix: str = "", monthly: bool = False) -> None:
    """The counts first and the dump last, so that a dump always has its counts."""
    for folder in (DAILY, MONTHLY) if monthly else (DAILY,):
        base = f"{folder}{stamp(now)}{suffix}"
        store.put_new(f"{base}.json", made.manifest())
        store.put_new(f"{base}.dump", made.data)


def newest_dump(names: Sequence[str]) -> str:
    """By the time in its name."""
    dumps = [(found.group(), n) for n in names if n.endswith(".dump") and (found := _STAMP.search(n))]
    if not dumps:
        raise BackupError("there is no backup to restore")
    return max(dumps)[1]


def restore_and_compare(
    store: Store, folder: Path, *, target: str = RESTORE_TARGET, run: Run = subprocess.run
) -> int:
    """Restore the newest dump into the throwaway database; the number of tables, all with the right count."""
    name = newest_dump(store.names(DAILY))
    manifest = json.loads(store.get(name.removesuffix(".dump") + ".json"))
    data = store.get(name)
    if hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise BackupError("the downloaded dump is not the one that was saved")
    path = folder / "restore.dump"
    path.write_bytes(data)
    url = make_url(target)
    args = [tool("pg_restore"), "--no-owner", "--no-acl", "--exit-on-error", f"--dbname={url.database}"]
    run_tool([*args, str(path)], url, NIGHTLY_TIMEOUT, run)
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            found = table_counts(conn)
    finally:
        engine.dispose()
    expected: dict[str, int] = manifest["counts"]
    wrong = sum(found.get(t) != expected.get(t) for t in found.keys() | expected.keys())
    if wrong or not expected:
        raise BackupError(f"{wrong} of {len(expected)} tables differ from the saved counts")
    return len(expected)
