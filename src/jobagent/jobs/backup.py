"""Back up the database to the private Azure container (README, "Backups").

    python -m jobagent.jobs.backup nightly              # now, whatever the time
    python -m jobagent.jobs.backup nightly --if-due     # timer runs: evenings, or the morning after a failure
    python -m jobagent.jobs.backup pre-migration        # only when alembic has something to apply

Exit 1 when a backup was needed and did not succeed: before a migration that stops the run. The backup health
check is pinged only by a nightly backup that Azure confirmed. Prints sizes and counts only.
"""

import argparse
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from jobagent.core import healthcheck
from jobagent.core.azure_blob import BlobError, BlobStore, azure_token, http_client
from jobagent.core.clock import now_utc
from jobagent.core.settings import Settings
from jobagent.db import backups
from jobagent.db.session import make_engine
from jobagent.jobs.run import configure_logging
from jobagent.pipeline import backup as tools

AZURE = ("azure_tenant_id", "backup_account", "backup_container")
StoreFactory = Callable[[Settings, str], tools.Store]


def open_store(settings: Settings, identity: str) -> BlobStore:
    """The container, signed in as `identity` (the setting that holds a client id)."""
    missing = [name.upper() for name in (*AZURE, identity) if getattr(settings, name) is None]
    if missing:
        raise BlobError(f"missing {', '.join(missing)}")
    client = http_client()
    token = azure_token(
        client,
        os.environ,
        tenant_id=settings.require("azure_tenant_id"),
        client_id=settings.require(identity),
    )
    return BlobStore(client, settings.require("backup_account"), settings.require("backup_container"), token)


def reason(exc: Exception) -> str:
    """Safe for public logs: our own messages, else the error's type."""
    return str(exc) if isinstance(exc, BlobError | tools.BackupError) else type(exc).__name__


def migration_pending(engine: Engine, config: str = "alembic.ini") -> bool:
    """Whether `alembic upgrade head` would change a database that already holds something."""
    heads = set(ScriptDirectory.from_config(Config(config)).get_heads())
    with engine.connect() as conn:
        current = set(MigrationContext.configure(conn).get_current_heads())
        if current == heads:
            return False
        tables = conn.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"))
        return bool(current) or tables.scalar_one() > 0


def _record(engine: Engine, action: Callable[[Session], int | None]) -> tuple[int | None, bool]:
    """Write to the ledger on its own connection: (the result, whether it worked)."""
    try:
        with Session(engine) as session:
            result = action(session)
            session.commit()
            return result, True
    except Exception as exc:
        print(f"backup: could not be recorded ({type(exc).__name__})", file=sys.stderr)
        return None, False


def make_backup(
    engine: Engine, settings: Settings, kind: str, now: datetime, store_factory: StoreFactory = open_store
) -> int:
    """Dump, upload, record. The exit code."""
    row_id, recorded = _record(engine, lambda s: backups.start(s, backups.BACKUP, kind))
    nightly = kind == backups.NIGHTLY
    monthly = False
    try:
        store = store_factory(settings, "backup_client_id")  # before the dump: a bad sign-in fails at once
        if nightly:
            with Session(engine) as session:
                monthly = backups.monthly_due(session, now)
        with tempfile.TemporaryDirectory() as folder:
            made = tools.dump(
                settings.require("database_url"),
                Path(folder) / "backup.dump",
                tools.NIGHTLY_TIMEOUT if nightly else tools.PRE_MIGRATION_TIMEOUT,
            )
        tools.upload(store, made, now, suffix="" if nightly else "-pre-migration", monthly=monthly)
    except Exception as exc:
        why = reason(exc)
        if row_id is not None:
            _record(engine, lambda s: backups.finish(s, row_id, error=why))
        print(f"backup: failed ({why})", file=sys.stderr)
        return 1
    size = len(made.data)
    counts: dict[str, Any] = {"bytes": size, "tables": len(made.counts)}
    counts |= {"monthly": backups.month(now)} if monthly else {}
    if row_id is not None:
        _, recorded = _record(engine, lambda s: backups.finish(s, row_id, **counts))
    also = ", also kept as the monthly copy" if monthly else ""
    print(f"backup: ok, {size / backups.MB:.1f} MB, {len(made.counts)} tables{also}")
    if not nightly:
        return 0  # the copy is safe; the ledger may be what this migration changes
    if settings.backup_healthcheck_url is not None:
        healthcheck.ping(settings.require("backup_healthcheck_url"))
    return 0 if recorded else 1


def set_outputs(**values: bool) -> None:
    """For the workflow's next job."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with Path(path).open("a", encoding="utf-8") as out:
            out.writelines(f"{name}={str(value).lower()}\n" for name, value in values.items())


def nightly(engine: Engine, settings: Settings, *, if_due: bool) -> int:
    now = now_utc()
    with Session(engine) as session:
        if if_due and not backups.backup_due(session, now):
            print("backup: not due (the last good one is under a day old)")
            return 0
        restore = backups.restore_due(session, now)
    code = make_backup(engine, settings, backups.NIGHTLY, now)
    if code == 0:
        set_outputs(made=True, restore_due=restore)
    return code


def pre_migration(engine: Engine, settings: Settings) -> int:
    if not migration_pending(engine):
        print("backup: no migration to apply, none needed")
        return 0
    return make_backup(engine, settings, backups.PRE_MIGRATION, now_utc())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobagent.jobs.backup", description="Back up the database.")
    parser.add_argument("kind", choices=["nightly", "pre-migration"])
    parser.add_argument("--if-due", action="store_true", help="nightly: only when one is due")
    args = parser.parse_args(argv)
    configure_logging()
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    engine = make_engine(settings.require("database_url"))
    try:
        if args.kind == "nightly":
            return nightly(engine, settings, if_due=args.if_due)
        return pre_migration(engine, settings)
    except Exception as exc:  # e.g. the database cannot be reached: the type only
        print(f"backup: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
