"""Shared test fixtures.

Sets `KRATER_DATABASE_URL` to the test database *before* anything under `krater` is imported, so every
module-level `get_settings()`/`get_engine()` singleton (app code, Alembic's `env.py`) targets it too.
"""

from __future__ import annotations

import os

os.environ["KRATER_ENV"] = "test"
# Never read OSG's live accounting from a test.
os.environ["KRATER_OSPOOL_ACCOUNTING_MODE"] = "fake"
from sqlalchemy.engine import make_url  # noqa: E402

_database_url = make_url(
    os.environ.get("KRATER_TEST_DATABASE_URL", "postgresql+psycopg://root:root@localhost:5432/krater_test")
)
# With `pytest -n 4` (pytest-xdist) each worker has a database of its own: krater_test_gw0, krater_test_gw1...
_worker = os.environ.get("PYTEST_XDIST_WORKER")
if _worker:
    _database_url = _database_url.set(database=f"{_database_url.database}_{_worker}")
os.environ["KRATER_DATABASE_URL"] = _database_url.render_as_string(hide_password=False)

from collections.abc import Generator  # noqa: E402
from pathlib import Path  # noqa: E402
from urllib.parse import parse_qs, urlparse  # noqa: E402

import pytest  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, select, text  # noqa: E402
from sqlalchemy.engine import URL, Engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from alembic import command  # noqa: E402
from krater.config import get_settings  # noqa: E402
from krater.db import get_engine, get_session  # noqa: E402
from krater.models import User  # noqa: E402
from krater.registry import FakeRegistry, get_registry  # noqa: E402
from krater.weave import StubWeaveClient, get_weave_client  # noqa: E402
from krater.web.app import create_app  # noqa: E402
from krater.web.logging_config import configure_logging  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent

# Fixture users from krater/weave/stub_users.json, named for what they're good for in tests.
MEMBER_SUB = "PWLMEMBERONE"
OTHER_MEMBER_SUB = "PWLMEMBERTWO"
REVIEWER_SUB = "PWLREVIEWERONE"
OTHER_REVIEWER_SUB = "PWLREVIEWERTWO"
ADMIN_SUB = "PWLADMINONE"
# A Patchwork member with no Weave role: still a Ganymede member.
NO_ROLE_SUB = "PWLNOROLE"


def pytest_make_parametrize_id(config, val, argname: str) -> str | None:
    """A short name for a test of a long text: pytest puts the name in an environment variable, and Windows takes only
    32,767 characters there."""
    return f"{argname}-of-{len(val)}" if isinstance(val, str | bytes) and len(val) > 1000 else None


def _create_database(url: URL) -> None:
    """Create this worker's database if it isn't there yet. The server's `postgres` database always is."""
    server = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    name = url.database
    with server.connect() as connection:
        if not connection.scalar(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}):
            connection.execute(text(f'CREATE DATABASE "{name}"'))


@pytest.fixture(scope="session")
def engine() -> Generator[Engine, None, None]:
    """The test database's engine, migrated to `head` once for the whole test session (once for each xdist worker)."""
    if _worker:
        _create_database(_database_url)
    alembic_cfg = Config(str(REPO_ROOT / "alembic.ini"))
    command.upgrade(alembic_cfg, "head")

    eng = get_engine()
    yield eng
    eng.dispose()


@pytest.fixture
def db_session(engine: Engine) -> Generator[Session, None, None]:
    """A `Session` bound to a connection-level transaction, rolled back after the test.

    Runs on a SAVEPOINT (`begin_nested`) so code under test can call `session.commit()` (or start its
    own nested transactions) without ending the outer transaction: a listener re-opens the SAVEPOINT
    every time one ends, and only the outer transaction rollback at teardown actually discards the
    test's writes.
    """
    connection = engine.connect()
    outer_transaction = connection.begin()
    # As in the compose file, whatever the test server has: a page prints a time as it is read, and says "UTC".
    connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    # As `krater.db.get_sessionmaker`: without autoflush, code that forgets to flush fails here as it would live.
    session = Session(bind=connection, autoflush=False, expire_on_commit=False)

    nested = connection.begin_nested()

    @event.listens_for(session, "after_transaction_end")
    def _restart_savepoint(sess: Session, transaction: object) -> None:
        nonlocal nested
        if not nested.is_active:
            nested = connection.begin_nested()

    try:
        yield session
    finally:
        event.remove(session, "after_transaction_end", _restart_savepoint)
        session.close()
        outer_transaction.rollback()
        connection.close()


@pytest.fixture(autouse=True)
def _no_live_price_checks(monkeypatch) -> None:
    """No test defers a live price check to a real queue; a test that cares records the calls itself."""
    from krater.web import live_quote

    monkeypatch.setattr(live_quote, "kick_live_quote", lambda key: None)
    monkeypatch.setattr(live_quote, "kick_live_table", lambda: None)


@pytest.fixture(autouse=True)
def compute_kicks(monkeypatch) -> list[str]:
    """No test defers a scheduler pass to a real queue. The list has an entry for each that would have been."""
    from krater.worker import app

    asked: list[str] = []
    monkeypatch.setattr(app.compute_schedule_now, "defer", lambda: asked.append("compute"))
    return asked


@pytest.fixture(autouse=True)
def model_kicks(monkeypatch) -> list[str]:
    """As `compute_kicks`, for the task that fetches models."""
    from krater.worker import app

    asked: list[str] = []
    monkeypatch.setattr(app.model_fetch, "defer", lambda **kwargs: asked.append("model"))
    return asked


@pytest.fixture
def weave_stub() -> StubWeaveClient:
    """A fresh stub Weave (the bundled fixture users) for this test. The `client` app uses it, so a test
    can change what Weave says mid-test (`set_roles`, `set_active`, `remove_user`)."""
    return StubWeaveClient()


@pytest.fixture(scope="session")
def _one_app(engine: Engine) -> FastAPI:
    """FastAPI works out each route's parameters at an app's first request, which takes longer than most tests. So the
    tests share one app. It comes after `engine`: Alembic's `fileConfig` disables loggers that already exist."""
    return create_app()


@pytest.fixture
def app(_one_app: FastAPI) -> Generator[FastAPI, None, None]:
    """The app, as `create_app` left it: no overrides, and its middleware made anew. A test of what `create_app` does
    with its settings calls it itself."""
    configure_logging(get_settings())  # a test of other settings replaces the log handler
    _one_app.dependency_overrides.clear()
    _one_app.middleware_stack = None
    yield _one_app
    _one_app.dependency_overrides.clear()


@pytest.fixture
def client(app: FastAPI, db_session: Session, weave_stub: StubWeaveClient) -> Generator[TestClient, None, None]:
    """A FastAPI `TestClient` with `get_session` overridden to the per-test transactional session, and
    `get_weave_client` to this test's `weave_stub`."""
    app.dependency_overrides[get_session] = lambda: db_session
    app.dependency_overrides[get_weave_client] = lambda: weave_stub
    # No test reaches a real registry. This one knows no image, so a submit goes ahead as when a registry can't say;
    # a test that cares sets its own (`app.dependency_overrides[get_registry]`).
    app.dependency_overrides[get_registry] = FakeRegistry

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def login_as(client: TestClient, db_session: Session):
    """Factory: sign `client` in as the stub user with the given `weave_sub`, via the real stub flow
    (the same `/login` -> `/auth/stub` -> `/auth/callback` round trip `tests/web/test_auth.py`
    exercises), and return the resulting `User` row.
    """

    def _login_as(weave_sub: str) -> User:
        login_response = client.get("/login", follow_redirects=False)
        assert login_response.status_code == 302
        state = parse_qs(urlparse(login_response.headers["location"]).query)["state"][0]

        callback_response = client.get(
            "/auth/callback", params={"code": weave_sub, "state": state}, follow_redirects=False
        )
        assert callback_response.status_code == 302, callback_response.text

        return db_session.execute(select(User).where(User.weave_sub == weave_sub)).scalar_one()

    return _login_as


def get_csrf_token(html: str) -> str:
    """Pull the `csrf_token` hidden field's value out of a rendered page, for posting a form back."""
    return html.split('name="csrf_token" value="')[1].split('"')[0]
