"""Backups over several days: when one is due, what the digest says, storage and trimming."""

import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from jobagent.core.settings import Settings
from jobagent.db import backups, ingest_runs, repo
from jobagent.db.backups import MB, NIGHTLY, PRE_MIGRATION
from jobagent.db.models import EvalLabel, IngestRun, Job
from jobagent.db.session import make_engine, to_sqlalchemy_url
from jobagent.jobs import backup as backup_job
from jobagent.jobs import restore_test as restore_job
from jobagent.jobs import run as run_module
from jobagent.jobs import trim as trim_job
from jobagent.jobs.run import digest_step
from jobagent.pipeline import backup as tools
from jobagent.pipeline.backup import BackupError, Dump
from tests.db.conftest import TEST_DATABASE_URL, DbHandle, needs_db
from tests.db.test_digest_send import PROFILE, add_jobs
from tests.db.test_digest_send import settings as settings
from tests.mail_fakes import FakeMailer
from tests.pipeline.test_backup import FakeStore

pytestmark = needs_db

EVENING = datetime(2026, 12, 27, 12, 30, tzinfo=UTC)  # 18:00 in India
MORNING = EVENING + timedelta(hours=13)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def record(
    session: Session, at: datetime, *, ok: bool | None = True, name: str = backups.BACKUP, **counts: Any
) -> None:
    """ok=None: still "running" (or killed)."""
    if name == backups.BACKUP:
        counts = {"kind": NIGHTLY, **counts}
    row_id = ingest_runs.start(session, name)
    if ok is not None:
        ingest_runs.finish(session, row_id, "ok" if ok else "failed", counts)
    session.execute(update(IngestRun).where(IngestRun.id == row_id).values(started_at=at, counts=counts))
    session.expire_all()


def said(session: Session, now: datetime) -> str:
    notice = backups.backup_notice(session, now)
    return notice.text if notice else ""


# --- when --------------------------------------------------------------------------------------------


def test_every_evening_and_in_the_morning_only_after_a_failure(session: Session) -> None:
    assert backups.backup_due(session, MORNING)  # never one before
    record(session, EVENING)
    assert not backups.backup_due(session, MORNING)
    assert backups.backup_due(session, EVENING + HOUR)
    assert backups.backup_due(session, EVENING + DAY)
    record(session, EVENING + DAY, ok=False)
    assert backups.backup_due(session, MORNING + DAY)


def test_a_pre_migration_backup_does_not_postpone_the_nightly_one(session: Session) -> None:
    record(session, EVENING)
    record(session, MORNING, kind=PRE_MIGRATION)
    record(session, EVENING + DAY, ok=False)
    assert backups.backup_due(session, MORNING + DAY)


def test_the_monthly_copy_is_made_once_and_made_up_after_a_failed_first(session: Session) -> None:
    first = datetime(2027, 1, 1, 12, 30, tzinfo=UTC)
    record(session, EVENING, monthly="2026-12")
    assert not backups.monthly_due(session, EVENING + DAY)
    assert backups.monthly_due(session, first)
    record(session, first, ok=False, monthly="2027-01")
    assert backups.monthly_due(session, first + DAY)
    record(session, first + DAY, monthly="2027-01")
    assert not backups.monthly_due(session, first + 2 * DAY)


def test_the_restore_test_is_weekly_and_tried_again_after_a_failure(session: Session) -> None:
    assert backups.restore_due(session, EVENING)
    record(session, EVENING, name=backups.RESTORE)
    assert not backups.restore_due(session, EVENING + 6 * DAY)
    assert backups.restore_due(session, EVENING + 7 * DAY)
    record(session, EVENING + 7 * DAY, ok=False, name=backups.RESTORE)
    assert backups.restore_due(session, EVENING + 8 * DAY)


# --- what the digest says ----------------------------------------------------------------------------


def test_no_backup_yet(session: Session) -> None:
    assert said(session, MORNING).startswith("There is no nightly database backup yet. Open https://")


def test_a_failed_or_killed_backup_is_said_until_a_good_one(session: Session) -> None:
    record(session, EVENING)
    assert said(session, MORNING) == ""
    record(session, EVENING + DAY, ok=False)
    text = said(session, MORNING + DAY)
    assert text.startswith(
        "The database backup on 28 Dec, 18:00 failed. The newest good one is from 27 Dec, 18:00. Open "
    )
    record(session, MORNING + DAY)
    assert said(session, MORNING + DAY + HOUR) == ""
    record(session, EVENING + 2 * DAY, ok=None)
    assert said(session, EVENING + 2 * DAY + HOUR / 2) == ""  # it may still be running
    assert "29 Dec, 18:00 failed" in said(session, MORNING + 2 * DAY)


def test_over_48_hours_old(session: Session) -> None:
    record(session, EVENING)
    assert said(session, EVENING + 2 * DAY) == ""
    assert said(session, EVENING + 2 * DAY + HOUR).startswith(
        "The newest nightly database backup is over 2 days old (27 Dec, 18:00)."
    )


def test_a_pre_migration_success_never_hides_a_failed_nightly_one(session: Session) -> None:
    record(session, EVENING - DAY)
    record(session, EVENING, ok=False)
    record(session, MORNING, kind=PRE_MIGRATION)
    assert "27 Dec, 18:00 failed. The newest good one is from 28 Dec, 07:00" in said(session, MORNING + HOUR)


def test_a_failed_pre_migration_backup_is_cleared_by_the_next_nightly_one(session: Session) -> None:
    record(session, EVENING)
    record(session, MORNING, ok=False, kind=PRE_MIGRATION)
    assert "28 Dec, 07:00 failed" in said(session, MORNING + HOUR)
    record(session, EVENING + DAY)
    assert said(session, EVENING + DAY + HOUR) == ""


def test_the_restore_test_failed_stuck_or_overdue(session: Session) -> None:
    for day in range(12):
        record(session, EVENING + day * DAY)
    assert said(session, MORNING + 8 * DAY) == ""  # none yet, but there is still time
    assert said(session, MORNING + 9 * DAY).startswith("No database backup has been test-restored yet.")
    record(session, EVENING, name=backups.RESTORE)
    assert said(session, MORNING + 8 * DAY) == ""
    assert "not been test-restored since 27 Dec" in said(session, MORNING + 9 * DAY)
    record(session, EVENING + 9 * DAY, name=backups.RESTORE, ok=None)
    assert "The weekly restore test on 5 Jan, 18:00 failed" in said(session, MORNING + 9 * DAY)


def test_a_failed_backup_comes_before_a_failed_restore_test(session: Session) -> None:
    record(session, EVENING)
    record(session, EVENING, ok=False, name=backups.RESTORE)
    record(session, EVENING + DAY, ok=False)
    assert "The database backup on" in said(session, MORNING + DAY)
    record(session, MORNING + DAY)
    assert "restore test" in said(session, MORNING + DAY + HOUR)


@pytest.mark.parametrize(
    ("percent", "key"),
    [(69, None), (70, "storage:70:2026-12"), (84, "storage:70:2026-12"), (85, "storage:85:2026-12")],
)
def test_storage_levels(percent: int, key: str | None) -> None:
    notice = backups.storage_notice(percent * 10 * MB, 1000, EVENING)
    assert (notice.key if notice else None) == key
    if notice:
        assert f"({percent}%)" in notice.text
        assert notice.text.endswith("#database-nearly-full")  # nothing after the link


def test_the_run_summary_line(session: Session, settings: Settings) -> None:
    assert backups.size_line(26 * MB, 1024) == "database: 26 MB of 1,024 MB (2%)"
    assert run_module.size_step(session, settings).startswith("database: ")


def test_the_limit_defaults_when_the_variable_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORAGE_LIMIT_MB", "")
    assert (Settings().storage_limit_mb or backups.DEFAULT_LIMIT_MB) == 1024
    monkeypatch.setenv("STORAGE_LIMIT_MB", "10240")
    assert Settings().storage_limit_mb == 10240


class Emails:
    def __init__(self, session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
        self.session, self.settings, self.mailer, self.now = session, settings, FakeMailer(), MORNING
        self.job = 100
        monkeypatch.setattr(run_module, "now_utc", lambda: self.now)

    def send(self, *, with_job: bool = True) -> str:
        if with_job:
            self.job += 1
            add_jobs(self.session, str(self.job))
        before = len(self.mailer.sent)
        run_id = repo.start_run(self.session)
        self.session.commit()
        digest_step(
            self.session,
            PROFILE,
            run_id=run_id,
            settings=self.settings,
            dry_run=False,
            mailer_factory=lambda _: self.mailer,
        )
        if len(self.mailer.sent) == before:
            return ""
        part = self.mailer.sent[-1].get_body(("plain",))
        assert part is not None
        return part.get_content()


@pytest.fixture
def emails(session: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Emails:
    return Emails(session, settings, monkeypatch)


def test_a_backup_warning_once_a_day_and_never_an_email_of_its_own(emails: Emails) -> None:
    assert emails.send(with_job=False) == ""
    assert "Warning: There is no nightly database backup yet." in emails.send()
    assert "backup" not in emails.send()  # the same day
    emails.now += DAY
    assert "no nightly database backup" in emails.send()


def test_a_failed_send_says_it_again(emails: Emails) -> None:
    emails.mailer.fail_sends = 1
    assert emails.send() == ""
    assert "no nightly database backup" in emails.send()


def test_storage_is_said_once_per_level(emails: Emails, monkeypatch: pytest.MonkeyPatch) -> None:
    size = 720 * MB
    monkeypatch.setattr(backups, "size_bytes", lambda _: size)
    assert "The database uses 720 MB of its 1,024 MB (70%)" in emails.send()
    emails.now += DAY
    assert "The database uses" not in emails.send()
    size = 880 * MB
    text = emails.send()
    assert "(85%)" in text
    assert text.count("The database uses") == 1


# --- the jobs, committed for real ----------------------------------------------------------------------


@pytest.fixture
def database(test_db: DbHandle, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A throwaway database of its own (the jobs commit and read the public schema): its URL."""
    name = f"{test_db.schema}_backup"
    admin = create_engine(to_sqlalchemy_url(TEST_DATABASE_URL), isolation_level="AUTOCOMMIT")
    url = make_url(to_sqlalchemy_url(TEST_DATABASE_URL)).set(database=name)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        full = url.render_as_string(hide_password=False)
        monkeypatch.setenv("DATABASE_URL", full)
        engine = make_engine(full)
        with engine.begin() as conn:
            IngestRun.metadata.create_all(conn)
        engine.dispose()
        yield full
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def rows(url: str) -> list[IngestRun]:
    engine = make_engine(url)
    with Session(engine, expire_on_commit=False) as session:
        found = list(session.scalars(select(IngestRun).order_by(IngestRun.id)))
    engine.dispose()
    return found


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr("jobagent.core.healthcheck.ping", lambda u, **_: calls.append(u) or True)
    monkeypatch.setenv("BACKUP_HEALTHCHECK_URL", "https://hc.example.com/PRIVATE")
    return calls


def fake_dump(monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> None:
    def dump(*_: Any, **__: Any) -> Dump:
        if error:
            raise error
        return Dump(b"x" * tools.MIN_BYTES, {"job": 3})

    monkeypatch.setattr(tools, "dump", dump)


def make(url: str, kind: str = NIGHTLY, store: Any = None) -> int:
    engine = make_engine(url)
    try:
        return backup_job.make_backup(engine, Settings(), kind, EVENING, lambda *_: store or FakeStore())
    finally:
        engine.dispose()


def test_a_good_nightly_backup(
    database: str, pings: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_dump(monkeypatch)
    store = FakeStore()
    assert make(database, store=store) == 0
    assert len(store.blobs) == 4  # daily and monthly, each with its counts
    [row] = rows(database)
    assert (row.status, row.counts["kind"], row.counts["monthly"]) == ("ok", NIGHTLY, "2026-12")
    assert pings == ["https://hc.example.com/PRIVATE"]
    out = capsys.readouterr()
    assert out.out == "backup: ok, 1.0 MB, 1 tables, also kept as the monthly copy\n"
    assert out.err == ""


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (BackupError("pg_dump: stopped after 600 s"), "pg_dump: stopped after 600 s"),
        (ValueError("PRIVATE host"), "ValueError"),
    ],
)
def test_a_failed_backup_is_recorded_and_never_pings(
    database: str,
    pings: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    why: str,
) -> None:
    fake_dump(monkeypatch, error)
    for kind in (NIGHTLY, PRE_MIGRATION):
        assert make(database, kind) == 1
    assert [(r.status, r.error, r.counts["kind"]) for r in rows(database)] == [
        ("failed", why, NIGHTLY),
        ("failed", why, PRE_MIGRATION),
    ]
    assert pings == []
    assert "PRIVATE" not in "".join(capsys.readouterr())


def test_what_the_restore_job_is_told(database: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The restore job starts on made=true with restore_due=true (or its box ticked), and on nothing else."""
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    now = EVENING
    monkeypatch.setattr(backup_job, "now_utc", lambda: now)
    monkeypatch.setattr(backup_job.make_backup, "__defaults__", (lambda *_: FakeStore(),))
    engine = make_engine(database)

    def nightly(at: datetime) -> tuple[int, str]:
        nonlocal now
        now = at
        outputs.write_text("")
        code = backup_job.nightly(engine, Settings(), if_due=True)
        with Session(engine) as session:  # rows are stamped by the database: move this one to `at`
            newest = session.scalars(select(IngestRun).order_by(IngestRun.id.desc()).limit(1)).one()
            newest.started_at = at if outputs.read_text() or code else newest.started_at
            session.commit()
        return code, outputs.read_text()

    fake_dump(monkeypatch)
    assert nightly(EVENING) == (0, "made=true\nrestore_due=true\n")
    assert nightly(MORNING) == (0, "")  # not due
    fake_dump(monkeypatch, BackupError("pg_dump: exit code 1"))
    assert nightly(EVENING + DAY) == (1, "")
    fake_dump(monkeypatch)
    with Session(engine) as session:
        record(session, EVENING, name=backups.RESTORE)
        session.commit()
    assert nightly(MORNING + DAY) == (0, "made=true\nrestore_due=false\n")
    engine.dispose()


def test_an_upload_that_fails_is_a_failed_backup(
    database: str, pings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Refuses(FakeStore):
        def put_new(self, name: str, data: bytes) -> None:
            if name.endswith(".dump"):
                raise backup_job.BlobError("upload: HTTP 403")
            super().put_new(name, data)

    fake_dump(monkeypatch)
    assert make(database, store=Refuses()) == 1
    assert rows(database)[0].error == "upload: HTTP 403"
    assert pings == []


def test_missing_azure_settings_are_a_failure_with_their_names(
    database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert backup_job.main(["nightly"]) == 1
    assert (
        "missing AZURE_TENANT_ID, BACKUP_ACCOUNT, BACKUP_CONTAINER, BACKUP_CLIENT_ID"
        in capsys.readouterr().err
    )


def test_before_a_migration(
    database: str, pings: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(root)
    engine = make_engine(database)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num varchar(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0001')"))
    monkeypatch.setattr(backup_job, "Settings", lambda: Settings.model_validate({"database_url": database}))
    assert backup_job.main(["pre-migration"]) == 1  # pending, and Azure is not set up: the run stops
    fake_dump(monkeypatch)
    store = FakeStore()
    assert make(database, PRE_MIGRATION, store) == 0
    assert all(name.endswith(("-pre-migration.json", "-pre-migration.dump")) for name in store.blobs)
    assert pings == []

    head = backup_job.ScriptDirectory.from_config(backup_job.Config("alembic.ini")).get_current_head()
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :head"), {"head": head})
    capsys.readouterr()
    assert backup_job.main(["pre-migration"]) == 0  # nothing to apply: no Azure settings needed
    assert "no migration to apply" in capsys.readouterr().out
    engine.dispose()


def test_an_empty_database_needs_no_backup_and_a_broken_ledger_does_not_stop_a_good_one(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    fake_dump(monkeypatch)
    engine = make_engine(database)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE ingest_run"))
    assert make(database, PRE_MIGRATION) == 0
    assert make(database, NIGHTLY) == 1
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    assert not backup_job.migration_pending(engine)
    engine.dispose()


def test_a_dump_that_is_too_small(database: str, tmp_path: Path) -> None:
    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        [path] = [a.removeprefix("--file=") for a in args if a.startswith("--file=")]
        Path(path).write_bytes(b"tiny")
        return subprocess.CompletedProcess(args, 0)

    with pytest.raises(BackupError, match=r"too small \(4 bytes\)"):
        tools.dump(database, tmp_path / "d", 5, run)


def test_counts_come_from_the_dumps_own_snapshot(
    database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row written while pg_dump runs is in neither the snapshot nor the counts."""
    monkeypatch.setattr(tools, "MIN_BYTES", 1)

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        [snapshot] = [a.removeprefix("--snapshot=") for a in args if a.startswith("--snapshot=")]
        engine = create_engine(database, isolation_level="REPEATABLE READ")
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO ingest_run (name) VALUES ('late')"))
        with engine.connect() as conn:  # what pg_dump --snapshot does
            conn.execute(text(f"SET TRANSACTION SNAPSHOT '{snapshot}'"))
            seen.append(conn.execute(text("SELECT count(*) FROM ingest_run")).scalar_one())
        engine.dispose()
        Path(next(a for a in args if a.startswith("--file=")).removeprefix("--file=")).write_bytes(b"d")
        return subprocess.CompletedProcess(args, 0)

    seen: list[int] = []
    made = tools.dump(database, tmp_path / "d", 5, run)
    assert (seen, made.counts["ingest_run"]) == ([0], 0)
    assert len(rows(database)) == 1


@pytest.mark.parametrize(("extra", "code", "status"), [(0, 0, "ok"), (1, 1, "failed")])
def test_the_restore_test_compares_every_table(
    database: str, monkeypatch: pytest.MonkeyPatch, extra: int, code: int, status: str
) -> None:
    engine = make_engine(database)
    with engine.connect() as conn:
        counts = tools.table_counts(conn)
    counts["ingest_run"] = 1 + extra  # the restore test's own row; the target here is the same database
    store = FakeStore()
    tools.upload(store, Dump(b"dump", counts), EVENING)
    calls: list[list[str]] = []

    def run(args: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    real = tools.restore_and_compare
    monkeypatch.setattr(tools, "restore_and_compare", lambda s, f: real(s, f, target=database, run=run))
    assert restore_job.restore_test(engine, Settings(), lambda *_: store) == code
    engine.dispose()
    [row] = rows(database)
    assert (row.name, row.status) == ("restore_test", status)
    assert row.error == (f"1 of {len(counts)} tables differ from the saved counts" if extra else None)
    assert "--exit-on-error" in calls[0]


# --- trimming ------------------------------------------------------------------------------------------


def close(session: Session, job_id: int, days: int, *, status: str = repo.STALE) -> None:
    session.execute(
        update(Job)
        .where(Job.id == job_id)
        .values(status=status, last_seen=EVENING - timedelta(days=days), description_text="Kafka é")
    )


def test_trim_empties_only_old_closed_unlabelled_jobs(session: Session) -> None:
    jobs = add_jobs(session, "1", "2", "3", "4", "5")
    close(session, jobs["1"], 400)
    close(session, jobs["2"], 340)  # closed for 11 months
    close(session, jobs["3"], 400, status=repo.ACTIVE)
    close(session, jobs["4"], 400)
    session.add(EvalLabel(company_slug="acme", source_job_id="4", label=0, shown_as="ranked"))
    close(session, jobs["5"], 400)
    session.execute(update(Job).where(Job.id == jobs["5"]).values(description_hash=None))
    hashes = select(Job.id, Job.description_hash)
    before = {i: found for i, found in session.execute(hashes)}
    emailed = repo.held_job_ids(session)

    size = 2 * len("Kafka é".encode())
    assert trim_job.trim(session, EVENING, apply=False) == (2, size)
    session.expire_all()
    assert all(session.scalars(select(Job.description_text)))
    assert trim_job.trim(session, EVENING, apply=True) == (2, size)
    session.expire_all()
    kept = {i for i, body in session.execute(select(Job.id, Job.description_text)) if body}
    assert kept == {jobs["2"], jobs["3"], jobs["4"]}
    after = {i: found for i, found in session.execute(hashes)}
    assert after == {**before, jobs["5"]: repo.description_hash("Kafka é")}
    assert repo.held_job_ids(session) == emailed
    assert trim_job.trim(session, EVENING, apply=True) == (0, 0)


@pytest.mark.parametrize("table", ["application", "job_decision"])
def test_trim_refuses_once_decisions_or_applications_exist(session: Session, table: str) -> None:
    session.execute(text(f"CREATE TABLE {table} (job_id integer)"))
    for apply in (False, True):
        with pytest.raises(trim_job.TrimRefusedError, match=table):
            trim_job.trim(session, EVENING, apply=apply)
