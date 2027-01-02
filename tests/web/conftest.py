"""Shared fixtures for tests/web: quick, direct-to-service project setup for a signed-in stub user.

HTTP-level tests exercise routing, auth wiring, CSRF and error-mapping -- the service layer's own
rules already have thorough unit tests in tests/services. So these fixtures skip the HTTP round trip
for *setup* (e.g. getting a project into `pending_review`) and call the service directly, using an
`Actor` built from the signed-in `User`'s roles as stub Weave reported them at sign-in.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import Project, ReviewDecision, ReviewSource, User
from krater.services import projects as project_service
from krater.services import users as user_service
from krater.services.actor import Actor
from krater.weave import StubWeaveClient
from tests.conftest import MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.factories import any_provider, new_project

#: A real PNG magic-byte header, for tests that need `confirm_screenshot`'s signature check to pass.
PNG_SIGNATURE = bytes((0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)) + b"\x00" * 8


def actor_for(user: User) -> Actor:
    """An `Actor` for `user`, with the roles Weave reported at their sign-in."""
    return user_service.cached_actor(user)


def _as(sub: str) -> dict[str, str]:
    """The headers of a request that the `krater` command makes for `sub`."""
    return {"Authorization": f"Bearer {StubWeaveClient.cli_token_for(sub)}"}


def _post(client: TestClient, url: str, page_url: str, **data):
    """Send a form to `url` with the CSRF token of `page_url`."""
    csrf = get_csrf_token(client.get(page_url).text)
    return client.post(url, data={"csrf_token": csrf, **data}, follow_redirects=False)


def _post_submit(client: TestClient, project_id, route: str = "submit"):
    return _post(client, f"/projects/{project_id}/{route}", f"/projects/{project_id}", criteria_read="yes")


@pytest.fixture
def compute_on(monkeypatch) -> None:
    """Compute on Vast, for the site and for the `krater` command."""
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def project(login_as, approved_project) -> Project:
    """An approved project of `MEMBER_SUB`. The reviewer is signed in after it."""
    return approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))


@pytest.fixture
def create_project(db_session: Session) -> Callable[..., Project]:
    """Factory: create a draft project for `user`, via the service (bypassing the HTTP form)."""

    def _create(user: User, **kwargs) -> Project:
        kwargs.setdefault("title", "Test Project")
        kwargs.setdefault("write_up", "A write-up.")
        kwargs.setdefault("budget_requested_cents", 10_000)
        return new_project(db_session, actor_for(user), **kwargs)

    return _create


@pytest.fixture
def submitted_project(db_session: Session, create_project: Callable[..., Project]) -> Callable[..., Project]:
    """Factory: create and submit a project for `user`, landing it in `pending_review`."""

    def _submit(user: User, **kwargs) -> Project:
        project = create_project(user, **kwargs)
        return project_service.submit(db_session, actor_for(user), project=project, criteria_read=True)

    return _submit


@pytest.fixture
def approved_project(
    db_session: Session, submitted_project: Callable[..., Project], weave_stub
) -> Callable[..., Project]:
    """Factory: create, submit and get `reviewer` to approve a project for `user`."""

    def _approve(user: User, reviewer: User, **kwargs) -> Project:
        project = submitted_project(user, **kwargs)
        project_service.record_review(
            db_session,
            actor_for(reviewer),
            revision=project.current_revision,
            decision=ReviewDecision.APPROVE,
            source=ReviewSource.WEB,
            weave_client=weave_stub,
        )
        db_session.refresh(project)
        any_provider(db_session, project)
        return project

    return _approve


@pytest.fixture
def revoke_membership(weave_stub: StubWeaveClient) -> Callable[[User], None]:
    """Lock an already-signed-in `user`'s account in the stub Weave, so `fresh_actor` sees on their *next* request
    that Weave no longer lets them use Krater."""

    def _revoke(user: User) -> None:
        assert weave_stub.get_user(user.weave_sub) is not None
        weave_stub.set_active(user.weave_sub, False)

    return _revoke
