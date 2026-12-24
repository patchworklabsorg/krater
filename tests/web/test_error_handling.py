"""Error pages: the generic-exception handler (a plain page with no traceback in production, propagates
otherwise), and HTML 403/404 pages for browsers while API callers keep JSON."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.web.routers import pages as pages_router


def _break_home_page(monkeypatch) -> None:
    def _boom(*args, **kwargs):
        raise RuntimeError("boom: something went wrong deep in a service")

    monkeypatch.setattr(pages_router.project_service, "list_projects_for_user", _boom)


def test_unexpected_error_shows_a_generic_page_in_production(client: TestClient, login_as, monkeypatch) -> None:
    from tests.conftest import MEMBER_SUB

    login_as(MEMBER_SUB)
    _break_home_page(monkeypatch)
    monkeypatch.setattr(get_settings(), "env", "production")

    # `ServerErrorMiddleware` (which our `Exception` handler ends up registered on) sends the response
    # and then *always* re-raises the original exception too, for a real server's own logging -- so a
    # default `TestClient` (raise_server_exceptions=True) would turn that back into a raised error here
    # instead of handing back the response it already sent. `raise_server_exceptions=False` is what lets
    # us actually inspect that response.
    no_raise_client = TestClient(client.app, raise_server_exceptions=False)
    no_raise_client.cookies = client.cookies

    response = no_raise_client.get("/")

    assert response.status_code == 500
    assert "boom" not in response.text
    assert "RuntimeError" not in response.text
    assert "Traceback" not in response.text
    assert "Something went wrong" in response.text
    # Still gets the same security headers as everything else.
    assert "Content-Security-Policy" in response.headers


def test_unexpected_error_propagates_outside_production(client: TestClient, login_as, monkeypatch) -> None:
    from tests.conftest import MEMBER_SUB

    login_as(MEMBER_SUB)
    _break_home_page(monkeypatch)
    # `env` stays "test" here -- the default the whole suite runs under.

    with pytest.raises(RuntimeError, match="boom"):
        client.get("/")


def test_unknown_url_shows_the_not_found_page_to_browsers(client: TestClient) -> None:
    response = client.get("/no-such-page", headers={"Accept": "text/html,application/xhtml+xml"})

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Not found" in response.text


def test_unknown_url_stays_json_for_api_callers(client: TestClient) -> None:
    response = client.get("/no-such-page", headers={"Accept": "application/json"})

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_missing_role_shows_the_not_allowed_page_to_browsers(client: TestClient, login_as) -> None:
    from tests.conftest import MEMBER_SUB

    login_as(MEMBER_SUB)
    response = client.get("/reviews", headers={"Accept": "text/html"})

    assert response.status_code == 403
    assert "Not allowed" in response.text


def test_signed_out_redirect_is_not_turned_into_an_error_page(client: TestClient) -> None:
    response = client.get("/reviews", headers={"Accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_a_production_500_carries_its_request_id_into_the_log_and_the_page(
    client: TestClient, login_as, monkeypatch, caplog
) -> None:
    from tests.conftest import MEMBER_SUB

    login_as(MEMBER_SUB)
    _break_home_page(monkeypatch)
    monkeypatch.setattr(get_settings(), "env", "production")
    # Alembic's `fileConfig` (run when the test database is migrated) disables loggers that already exist.
    monkeypatch.setattr(logging.getLogger("krater.web.app"), "disabled", False)
    no_raise_client = TestClient(client.app, raise_server_exceptions=False)
    no_raise_client.cookies = client.cookies

    response = no_raise_client.get("/")

    request_id = response.headers["X-Request-ID"]
    assert request_id in response.text
    (record,) = [r for r in caplog.records if r.getMessage().startswith("unhandled exception")]
    assert record.request_id == request_id


def test_weave_being_down_shows_a_page_to_browsers(client: TestClient, login_as, weave_stub, monkeypatch) -> None:
    from krater.weave import WeaveUnavailableError
    from tests.conftest import MEMBER_SUB

    login_as(MEMBER_SUB)

    def _down(sub: str, *, fresh: bool = False):
        raise WeaveUnavailableError("down")

    monkeypatch.setattr(weave_stub, "get_user", _down)

    page = client.get("/projects/new", headers={"Accept": "text/html"})
    api = client.get("/projects/new", headers={"Accept": "application/json"})

    assert page.status_code == 503
    assert "Weave isn't answering" in page.text
    assert api.status_code == 503
    assert api.json() == {"detail": "Weave is unavailable"}


def test_the_api_docs_are_off_in_production(monkeypatch) -> None:
    from krater.web.app import create_app

    monkeypatch.setattr(get_settings(), "env", "production")
    app = create_app()

    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None


def test_a_500_after_a_failed_write_still_shows_the_page(client: TestClient, login_as, db_session, monkeypatch) -> None:
    """The header reads the signed-in user, which fails too while the request's transaction is broken."""
    from krater.models import User
    from krater.services import projects as project_service
    from tests.conftest import MEMBER_SUB, get_csrf_token

    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)

    def _breaks_a_constraint(session, actor, **answers):
        session.add(User(weave_sub=MEMBER_SUB))
        session.flush()

    monkeypatch.setattr(project_service, "create_project", _breaks_a_constraint)
    monkeypatch.setattr(get_settings(), "env", "production")
    no_raise_client = TestClient(client.app, raise_server_exceptions=False)
    no_raise_client.cookies = client.cookies

    response = no_raise_client.post(
        "/projects/new", data={"csrf_token": csrf, "title": "Rover", "write_up": "x", "poc_budget": "10"}
    )

    assert response.status_code == 500
    assert "Something went wrong" in response.text


def test_an_unexpected_error_in_the_api_is_json_with_a_reference(client: TestClient, monkeypatch) -> None:
    from krater.web.routers import api

    def _boom():
        raise RuntimeError("boom")

    client.app.dependency_overrides[api.api_actor] = _boom
    monkeypatch.setattr(get_settings(), "env", "production")
    no_raise_client = TestClient(client.app, raise_server_exceptions=False)

    response = no_raise_client.get("/api/v1/projects")

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] in response.json()["error"]
    assert "boom" not in response.text


def test_a_mangled_link_is_a_not_found_page_not_json(client: TestClient, login_as) -> None:
    from tests.conftest import MEMBER_SUB

    login_as(MEMBER_SUB)

    response = client.get("/projects/not-an-id", headers={"accept": "text/html"})

    assert response.status_code == 404
    assert "There&#39;s nothing here" in response.text or "There's nothing here" in response.text


def test_a_parameter_that_cannot_be_read_gets_a_page_too(client: TestClient) -> None:
    response = client.get("/pricing/history?days=soon", headers={"accept": "text/html"})

    assert response.status_code == 400
    assert "read part of what you sent" in response.text


@pytest.fixture
def closing_client(client: TestClient, db_session) -> TestClient:
    """`client`, with a session for each request that is closed before an error page is made, as outside the tests."""
    from sqlalchemy.orm import Session

    from krater.db import get_session

    def _session():
        with Session(
            bind=db_session.connection(),
            join_transaction_mode="create_savepoint",
            autoflush=False,
            expire_on_commit=False,
        ) as session:
            yield session

    client.app.dependency_overrides[get_session] = _session
    return client


def test_a_hidden_character_in_a_proposal_gets_a_page_that_says_so(closing_client: TestClient, login_as) -> None:
    from tests.conftest import ADMIN_SUB, get_csrf_token

    login_as(ADMIN_SUB)
    csrf = get_csrf_token(closing_client.get("/projects/new").text)

    response = closing_client.post(
        "/projects/new",
        data={"csrf_token": csrf, "title": "Ro\x00ver", "write_up": "x", "poc_budget": "10"},
        headers={"accept": "text/html"},
    )

    assert response.status_code == 400
    assert "a hidden character in some text" in response.text
    assert 'href="/admin"' in response.text  # by what the session remembers


def test_a_500_after_a_failed_write_shows_the_page_when_the_session_is_closed(
    closing_client: TestClient, login_as, monkeypatch
) -> None:
    from krater.models import User
    from krater.services import projects as project_service
    from tests.conftest import MEMBER_SUB, get_csrf_token

    login_as(MEMBER_SUB)
    csrf = get_csrf_token(closing_client.get("/projects/new").text)

    def _breaks_a_constraint(session, actor, **answers):
        session.add(User(weave_sub=MEMBER_SUB))
        session.flush()

    monkeypatch.setattr(project_service, "create_project", _breaks_a_constraint)
    monkeypatch.setattr(get_settings(), "env", "production")
    no_raise_client = TestClient(closing_client.app, raise_server_exceptions=False)
    no_raise_client.cookies = closing_client.cookies

    response = no_raise_client.post(
        "/projects/new", data={"csrf_token": csrf, "title": "Rover", "write_up": "x", "poc_budget": "10"}
    )

    assert response.status_code == 500
    assert "Something went wrong" in response.text
