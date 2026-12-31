"""A migration that loses a lock to live traffic tries again (`alembic/env.py`).

The old release serves while a new one migrates. On 2026-12-31 a production deploy failed on a deadlock between
`c4d8e2f7a915`, which alters two busy tables, and a query of the old release (issue #353).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Generator
from types import SimpleNamespace

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

import krater.config
from alembic import command
from tests.conftest import REPO_ROOT, _create_database, _database_url

BEFORE = "f1c6a9d3b2e8"
TWO_TABLES = "c4d8e2f7a915"  # alters compute_jobs, then partner_machines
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
    command.upgrade(CONFIG, BEFORE)
    yield create_engine(url, poolclass=NullPool)
    with server.connect() as connection:
        connection.execute(drop)


def _revision(engine: Engine) -> str:
    with engine.connect() as connection:
        return connection.scalar(text("SELECT version_num FROM alembic_version"))


def test_a_migration_that_waits_too_long_for_a_lock_tries_again(old_release, monkeypatch):
    traffic = old_release.connect()
    traffic.execute(text("SELECT 1 FROM partner_machines"))  # the open transaction keeps its lock
    pauses = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        # The failed try let go of the first table, so the old release goes on.
        traffic.execute(text("SET LOCAL lock_timeout = '1s'"))
        traffic.execute(text("SELECT 1 FROM compute_jobs"))
        traffic.close()

    monkeypatch.setattr(time, "sleep", pause)
    command.upgrade(CONFIG, TWO_TABLES)

    assert len(pauses) == 1
    assert _revision(old_release) == TWO_TABLES


def test_a_migration_that_deadlocks_tries_again(old_release, monkeypatch):
    traffic = old_release.connect()
    # Postgres ends the one whose deadlock_timeout (1 s) passes first: the migration, not this connection.
    traffic.execute(text("SET LOCAL deadlock_timeout = '30s'"))
    traffic.execute(text("SELECT 1 FROM partner_machines"))
    real_sleep = time.sleep
    pauses = []

    def read_the_other_table() -> None:
        with old_release.connect() as watcher:
            locked = text(
                "SELECT 1 FROM pg_locks WHERE relation = 'compute_jobs'::regclass AND mode = 'AccessExclusiveLock'"
            )
            for _ in range(200):
                if watcher.scalar(locked):
                    break
                real_sleep(0.02)
        traffic.execute(text("SELECT 1 FROM compute_jobs"))
        traffic.close()

    reader = threading.Thread(target=read_the_other_table)

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        reader.join(timeout=10)

    monkeypatch.setattr(time, "sleep", pause)
    reader.start()
    command.upgrade(CONFIG, TWO_TABLES)

    assert len(pauses) == 1
    assert _revision(old_release) == TWO_TABLES


def test_any_other_error_fails_at_once(old_release, monkeypatch):
    with old_release.begin() as connection:
        connection.execute(text("ALTER TABLE partner_machines ADD COLUMN gets_ahead JSONB"))
    pauses = []
    monkeypatch.setattr(time, "sleep", pauses.append)

    with pytest.raises(ProgrammingError, match="already exists"):
        command.upgrade(CONFIG, TWO_TABLES)

    assert pauses == []
    assert _revision(old_release) == BEFORE
