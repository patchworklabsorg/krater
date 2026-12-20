"""HTTP-level tests for the repository access check at submit: Krater refuses a GitHub repository that Stash (as
pwlbot) can't read, and takes the link whenever Stash can't say. The rule is in tests/services/test_repo_access.py,
the client and the fail-open checker in tests/stash/test_access.py."""

from __future__ import annotations

import html

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import ProjectStatus
from krater.services import projects as project_service
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, READABLE, Access, AccessChecker
from krater.stash.client import StashClient
from krater.weave import StubWeaveClient
from krater.web.routers.projects import get_stash_access
from tests.conftest import MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_application_form import ANSWERS

REPO = "https://github.com/someone/rover"
REFUSED = (
    "Krater can't read this repository. If it is private, invite pwlbot (https://github.com/pwlbot) to it with read "
    "access, then submit again (it can take up to a minute to count). If not, check the URL."
)


class FakeAccess:
    """Stands in for `AccessChecker`: answers `answer` and records what it was asked."""

    def __init__(self, answer: Access) -> None:
        self.answer = answer
        self.asked: list[str] = []

    def result(self, url: str) -> Access:
        self.asked.append(url)
        return self.answer


@pytest.fixture
def stash_access(client: TestClient):
    """Set what the fake Stash answers: `stash_access(Access(...))`."""

    def _set(answer: Access) -> FakeAccess:
        fake = FakeAccess(answer)
        client.app.dependency_overrides[get_stash_access] = lambda: fake
        return fake

    return _set


def _post_submit(client: TestClient, project_id, route: str = "submit"):
    csrf = get_csrf_token(client.get(f"/projects/{project_id}").text)
    return client.post(
        f"/projects/{project_id}/{route}", data={"csrf_token": csrf, "criteria_read": "yes"}, follow_redirects=False
    )


@pytest.fixture(autouse=True)
def _answered(weave_stub: StubWeaveClient) -> None:
    weave_stub.set_demographics_answered(MEMBER_SUB, True)


@pytest.mark.parametrize("result", [READABLE, NOT_CHECKED])
def test_a_repository_stash_can_read_or_cannot_check_is_taken(
    client: TestClient, login_as, create_project, db_session: Session, stash_access, result: str
) -> None:
    fake = stash_access(Access(result, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    response = _post_submit(client, project.id)

    assert response.status_code == 303
    assert fake.asked == [REPO]
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_a_repository_pwlbot_cannot_read_is_refused_with_a_field_error(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    response = _post_submit(client, project.id)

    assert response.status_code == 422
    page = html.unescape(response.text)
    assert f'<p class="field-error">{REFUSED}</p>' in page
    assert f"{REPO}: {REFUSED}" in page  # the message at the top names the link
    assert "Some answers are missing" not in page
    db_session.refresh(project)
    assert project.status is ProjectStatus.DRAFT
    assert project.current_revision.submitted_at is None

    # The team invites pwlbot, and the same submit goes through.
    stash_access(Access(READABLE, "pwlbot"))
    assert _post_submit(client, project.id).status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_save_and_submit_keeps_the_draft_and_names_the_repository(
    client: TestClient, login_as, db_session: Session, stash_access
) -> None:
    stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    priced = {
        f"{p}_{k}": v
        for p in ("poc", "full")
        for k, v in {"gpu": "other", "gpu_other": "RTX A4000", "gpu_count": "1", "rate": "0.50"}.items()
    }
    data = {
        "csrf_token": csrf,
        **ANSWERS,
        **priced,
        "repo_url": REPO,
        "form_action": "submit",
        "criteria_read": "yes",
    }

    response = client.post("/projects/new", data=data, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith("/edit?check=1")
    page = html.unescape(client.get(response.headers["location"]).text)
    assert "isn't submitted yet" in page
    assert f"{REPO}: {REFUSED}" in page
    # The redirected page marks the repository field, without asking Stash again.
    assert f'<p class="field-error">{REFUSED}</p>' in page
    # Only once: a reload doesn't keep a stale mark.
    again = html.unescape(client.get(response.headers["location"]).text)
    assert f'<p class="field-error">{REFUSED}</p>' not in again


def test_an_unticked_box_and_a_refused_repository_show_both_messages(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)

    response = client.post(f"/projects/{project.id}/submit", data={"csrf_token": csrf}, follow_redirects=False)

    assert response.status_code == 422
    page = html.unescape(response.text)
    assert f"{REPO}: {REFUSED}" in page
    assert "Read the Ganymede Submission Criteria" in page
    assert "Some answers are missing" not in page


def test_a_submit_that_cannot_go_through_asks_stash_nothing(
    client: TestClient, login_as, submitted_project, db_session: Session, stash_access
) -> None:
    fake = stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    project = submitted_project(login_as(MEMBER_SUB), repo_url=REPO)  # already submitted
    db_session.commit()

    response = _post_submit(client, project.id)

    assert response.status_code == 303  # the usual "nothing to submit" redirect
    assert fake.asked == []


def test_someone_off_the_team_asks_stash_nothing(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    fake = stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()
    login_as(REVIEWER_SUB)

    _post_submit(client, project.id)

    assert fake.asked == []
    db_session.refresh(project)
    assert project.status is ProjectStatus.DRAFT


def test_a_completion_with_a_repository_pwlbot_cannot_read_is_refused(
    client: TestClient, login_as, approved_project, db_session: Session, stash_access
) -> None:
    reviewer = login_as(REVIEWER_SUB)
    member = login_as(MEMBER_SUB)
    project = approved_project(member, reviewer, repo_url=REPO)
    project_service.start_completion(db_session, actor_for(member), project=project)
    db_session.commit()
    stash_access(Access(NEEDS_ACCESS, "pwlbot"))

    response = _post_submit(client, project.id, route="submit-completion")

    assert response.status_code == 422
    assert REFUSED in html.unescape(response.text)
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED


def test_a_link_off_github_is_not_checked(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    fake = stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url="https://gitlab.com/someone/rover")
    db_session.commit()

    assert _post_submit(client, project.id).status_code == 303
    assert fake.asked == []


def test_without_a_stash_url_the_repository_is_taken(
    client: TestClient, login_as, create_project, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real dependency, with KRATER_STASH_URL blank (the test default).
    monkeypatch.setattr(get_settings(), "stash_url", "")
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    assert _post_submit(client, project.id).status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_a_stash_that_times_out_lets_the_submit_through(
    client: TestClient, login_as, create_project, db_session: Session, weave_stub: StubWeaveClient
) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    settings = get_settings().model_copy(update={"stash_url": "https://stash.test"})
    stash = StashClient(settings.stash_url, http_client=httpx.Client(transport=httpx.MockTransport(slow)))
    client.app.dependency_overrides[get_stash_access] = lambda: AccessChecker(settings, weave_stub, client=stash)
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    assert _post_submit(client, project.id).status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW
