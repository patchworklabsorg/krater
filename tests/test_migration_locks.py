"""A migration that loses a lock to live traffic tries again (`alembic/env.py`).

The old release serves while a new one migrates. On 2026-12-31 a production deploy failed on a deadlock between
`c4d8e2f7a915`, which alters two busy tables, and a query of the old release (issue #353).
"""

from __future__ import annotations

import logging.config
import threading
import time
from collections.abc import Generator
from types import SimpleNamespace

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.pool import NullPool

import krater.config
from alembic import command
from tests.conftest import REPO_ROOT, _create_database, _database_url

BEFORE = "f1c6a9d3b2e8"
TWO_TABLES = "c4d8e2f7a915"  # alters compute_jobs, then partner_machines
NEXT = "a6d2f9c3e7b1"  # alters compute_provider_settings
CONFIG = Config(str(REPO_ROOT / "alembic.ini"))


@pytest.fixture
def old_release(monkeypatch: pytest.MonkeyPatch) -> Generator[Engine, None, None]:
    """A database of its own, at the revision before the two-table migration."""
    url = _database_url.set(database=f"{_database_url.database}_locks")
    server = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    drop = text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')
    with server.connect() as connection:
        connection.execute(drop)
    _create_database(url)
    settings = SimpleNamespace(database_url=url.render_as_string(hide_password=False))
    monkeypatch.setattr(krater.config, "get_settings", lambda: settings)
    # `env.py` sets up logging, which turns off every logger that exists: later tests in this process need theirs.
    monkeypatch.setattr(logging.config, "fileConfig", lambda *args, **kwargs: None)
    command.upgrade(CONFIG, BEFORE)
    yield create_engine(url, poolclass=NullPool)
    with server.connect() as connection:
        connection.execute(drop)


def _revision(engine: Engine) -> str:
    with engine.connect() as connection:
        return connection.scalar(text("SELECT version_num FROM alembic_version"))


def test_a_migration_gives_way_to_a_query_that_wants_its_tables_in_the_other_order(old_release, monkeypatch):
    """The deadlock of issue #353. The migration gives way, and the query of the old release goes on."""
    migration_has_the_first_lock = threading.Event()
    reading = threading.Event()
    failures, pauses = [], []

    def old_release_query() -> None:
        try:
            with old_release.connect() as traffic, old_release.connect() as watcher:
                traffic.execute(text("SELECT 1 FROM partner_machines"))
                reading.set()
                locked = text(
                    "SELECT 1 FROM pg_locks WHERE relation = 'compute_jobs'::regclass AND mode = 'AccessExclusiveLock'"
                )
                while not watcher.scalar(locked):
                    watcher.rollback()
                migration_has_the_first_lock.set()
                traffic.execute(text("SELECT 1 FROM compute_jobs"))
        except Exception as exc:  # noqa: BLE001 - the main thread asserts that there is none
            failures.append(exc)

    query = threading.Thread(target=old_release_query, daemon=True)

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        query.join(timeout=20)

    monkeypatch.setattr(time, "sleep", pause)
    query.start()
    assert reading.wait(timeout=20)
    command.upgrade(CONFIG, TWO_TABLES)

    assert migration_has_the_first_lock.is_set()
    assert failures == []
    assert len(pauses) == 1
    assert _revision(old_release) == TWO_TABLES


def test_a_new_try_continues_after_the_migrations_that_are_done(old_release, monkeypatch):
    traffic = old_release.connect()
    traffic.execute(text("SELECT 1 FROM compute_provider_settings"))  # the open transaction keeps its lock
    revisions = []

    def pause(seconds: float) -> None:
        revisions.append(_revision(old_release))
        traffic.close()

    monkeypatch.setattr(time, "sleep", pause)
    command.upgrade(CONFIG, NEXT)

    assert revisions == [TWO_TABLES]
    assert _revision(old_release) == NEXT


def test_a_lock_that_stays_taken_fails_the_deploy_in_the_end(old_release, monkeypatch):
    clock, skipped, pauses = time.monotonic, 0, []

    def pause(seconds: float) -> None:
        nonlocal skipped
        pauses.append(seconds)
        skipped += 200

    monkeypatch.setattr(time, "monotonic", lambda: clock() + skipped)
    monkeypatch.setattr(time, "sleep", pause)
    with old_release.connect() as traffic:
        traffic.execute(text("SELECT 1 FROM partner_machines"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.upgrade(CONFIG, TWO_TABLES)

    assert len(pauses) == 2  # 5 minutes, at 200 seconds a pause
    assert _revision(old_release) == BEFORE


def test_a_relative_target_does_not_try_again(old_release, monkeypatch):
    pauses = []
    monkeypatch.setattr(time, "sleep", pauses.append)
    cfg = Config(str(REPO_ROOT / "alembic.ini"), cmd_opts=SimpleNamespace(revision="+1"))
    with old_release.connect() as traffic:
        traffic.execute(text("SELECT 1 FROM partner_machines"))
        with pytest.raises(OperationalError, match="lock timeout"):
            command.upgrade(cfg, "+1")

    assert pauses == []


def test_any_other_error_fails_at_once(old_release, monkeypatch):
    with old_release.begin() as connection:
        connection.execute(text("ALTER TABLE partner_machines ADD COLUMN gets_ahead JSONB"))
    pauses = []
    monkeypatch.setattr(time, "sleep", pauses.append)

    with pytest.raises(ProgrammingError, match="already exists"):
        command.upgrade(CONFIG, TWO_TABLES)

    assert pauses == []
    assert _revision(old_release) == BEFORE
