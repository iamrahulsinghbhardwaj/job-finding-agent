"""Prove that the newest backup works: restore it into a throwaway Postgres on the runner and compare the
rows of every table with the counts saved beside it.

    python -m jobagent.jobs.restore_test      # in the restore job of .github/workflows/backup.yml

Signs in as the read-only identity. The target is fixed in pipeline/backup (localhost), never a setting; the
real database is used only to record the result. Prints counts only.
"""

import sys
import tempfile
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from jobagent.core.settings import Settings
from jobagent.db import backups
from jobagent.db.session import make_engine
from jobagent.jobs.backup import StoreFactory, open_store, reason
from jobagent.jobs.run import configure_logging
from jobagent.pipeline import backup as tools


def restore_test(engine: Engine, settings: Settings, store_factory: StoreFactory = open_store) -> int:
    with Session(engine) as session:
        row_id = backups.start(session, backups.RESTORE)
        session.commit()
    error, tables = None, 0
    try:
        store = store_factory(settings, "restore_client_id")
        with tempfile.TemporaryDirectory() as folder:
            tables = tools.restore_and_compare(store, Path(folder))
    except Exception as exc:
        error = reason(exc)
    with Session(engine) as session:
        backups.finish(session, row_id, error=error, tables=tables)
        session.commit()
    if error:
        print(f"restore test: failed ({error})", file=sys.stderr)
        return 1
    print(f"restore test: ok, {tables} tables match")
    return 0


def main() -> int:
    configure_logging()
    settings = Settings()
    if settings.database_url is None:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    engine = make_engine(settings.require("database_url"))
    try:
        return restore_test(engine, settings)
    except Exception as exc:
        print(f"restore test: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
