"""The "Before you can submit" list on a draft's project and edit pages (`krater.services.submit_checks`, docs/SPEC.md
"Before you can submit"): every check a submit makes, shown before the team presses submit, without changing
anything and without the page waiting on Stash."""

from __future__ import annotations

import html
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import ProjectStatus, RevisionKind
from krater.slack import get_slack_client
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, READABLE, Access
from krater.weave import StubWeaveClient
from krater.web.routers import projects as projects_router
from krater.web.routers.projects import get_stash_access
from tests.conftest import MEMBER_SUB, REVIEWER_SUB
from tests.web.test_projects_slack_membership import GUEST_SUB

REPO = "https://github.com/someone/rover"
WEAVE_ISSUER = "https://weave.example.test"


class FakeAccess:
    def __init__(self, answer: Access) -> None:
        self.answer = answer
        self.asked: list[str] = []

    def result(self, url: str) -> Access:
        self.asked.append(url)
        return self.answer

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _setup(monkeypatch, weave_stub: StubWeaveClient) -> Iterator[None]:
    monkeypatch.setattr(get_settings(), "weave_issuer", WEAVE_ISSUER)
    weave_stub.set_demographics_answered(MEMBER_SUB, True)
    projects_router._CHECKLIST_ACCESS.clear()
    yield
    projects_router._CHECKLIST_ACCESS.clear()


@pytest.fixture
def stash_access(client: TestClient) -> Callable[[Access], FakeAccess]:
    def _set(answer: Access) -> FakeAccess:
        fake = FakeAccess(answer)
        client.app.dependency_overrides[get_stash_access] = lambda: fake
        return fake

    return _set


def _item(page: str, key: str) -> str:
    """The `<li>` of item `key` on `page`."""
    start = page.rindex("<li", 0, page.index(f'data-submit-check="{key}"'))
    return page[start : page.index("</li>", start)]


def test_a_complete_draft_is_ready_and_only_the_box_is_left(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    project = create_project(login_as(MEMBER_SUB))
    project.current_revision.criteria_read_at = None  # the factory ticks it
    db_session.commit()

    page = client.get(f"/projects/{project.id}").text

    assert "Before you can submit" in page
    for key in ("answers", "slack", "demographics"):
        assert "submit-check--done" in _item(page, key), key
    assert "submit-check--todo" in _item(page, "criteria")
    assert 'data-submit-check="repository"' not in page  # no GitHub link to check
    assert "Ready to submit." in page
    assert "to do first" not in page


def test_missing_answers_are_counted_and_linked(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    project = create_project(login_as(MEMBER_SUB), write_up="")
    db_session.commit()

    page = client.get(f"/projects/{project.id}").text

    item = _item(page, "answers")
    assert "submit-check--todo" in item
    assert "missing or too long" in item
    assert f'href="/projects/{project.id}/edit?check=1"' in item
    assert "Ready to submit." not in page
    assert "to do first" in page  # in the list and in the "Not submitted yet" banner


def test_unanswered_demographics_link_to_weave_and_back(
    client: TestClient, login_as, create_project, db_session: Session, weave_stub: StubWeaveClient
) -> None:
    weave_stub.set_demographics_answered(MEMBER_SUB, False)
    project = create_project(login_as(MEMBER_SUB))
    db_session.commit()

    item = html.unescape(_item(client.get(f"/projects/{project.id}").text, "demographics"))

    assert "submit-check--todo" in item
    assert f"{WEAVE_ISSUER}/profile/demographics?return_to=" in item
    assert f"%2Fprojects%2F{project.id}" in item


def test_weave_not_saying_about_demographics_does_not_block(
    client: TestClient, login_as, create_project, db_session: Session, weave_stub: StubWeaveClient
) -> None:
    weave_stub.set_demographics_answered(MEMBER_SUB, None)  # as the submit lets it through
    project = create_project(login_as(MEMBER_SUB))
    db_session.commit()

    assert "submit-check--done" in _item(client.get(f"/projects/{project.id}").text, "demographics")


def test_a_slack_guest_is_told_to_join_and_accept_the_code(
    client: TestClient, login_as, create_project, db_session: Session, weave_stub: StubWeaveClient
) -> None:
    weave_stub.set_demographics_answered(GUEST_SUB, True)
    project = create_project(login_as(GUEST_SUB))
    db_session.commit()

    item = _item(client.get(f"/projects/{project.id}").text, "slack")

    assert "submit-check--todo" in item
    assert "accept the code of conduct" in item
    assert f'href="{WEAVE_ISSUER}"' in item


def test_an_exempt_slack_guest_is_told_to_ask_a_slack_admin(
    client: TestClient, login_as, create_project, db_session: Session, weave_stub: StubWeaveClient
) -> None:
    weave_stub.set_demographics_answered(GUEST_SUB, True)
    weave_stub.set_onboarding(GUEST_SUB, slack_required=None, code_of_conduct_required=False)
    project = create_project(login_as(GUEST_SUB))
    db_session.commit()

    item = _item(client.get(f"/projects/{project.id}").text, "slack")

    assert "submit-check--todo" in item
    assert "ask a Slack admin" in item


def test_slack_is_done_when_the_project_needs_none(
    client: TestClient, login_as, create_project, db_session: Session, weave_stub: StubWeaveClient
) -> None:
    weave_stub.set_demographics_answered(GUEST_SUB, True)
    weave_stub.set_onboarding(GUEST_SUB, slack_required=False, code_of_conduct_required=None)
    project = create_project(login_as(GUEST_SUB))
    db_session.commit()

    item = _item(client.get(f"/projects/{project.id}").text, "slack")

    assert "submit-check--done" in item
    assert "not needed" in item


def test_slack_down_reads_as_unknown_not_as_a_blocker(
    client: TestClient, login_as, create_project, db_session: Session, monkeypatch
) -> None:
    project = create_project(login_as(MEMBER_SUB))
    db_session.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("slack is down")

    monkeypatch.setattr(get_slack_client(), "get_user_info", boom)
    page = client.get(f"/projects/{project.id}").text

    assert "submit-check--unknown" in _item(page, "slack")
    assert "Ready to submit." in page


def test_the_page_never_waits_on_stash_and_loads_the_repository_after(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    fake = stash_access(Access(NEEDS_ACCESS, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    page = client.get(f"/projects/{project.id}").text
    assert fake.asked == []
    assert "submit-check--unknown" in _item(page, "repository")
    assert f'data-repository-url="/projects/{project.id}/submit-checks/repository"' in page

    fragment = client.get(f"/projects/{project.id}/submit-checks/repository").text
    assert fake.asked == [REPO]
    assert "submit-check--todo" in fragment
    assert "invite pwlbot" in fragment


@pytest.mark.parametrize("result", [READABLE, NOT_CHECKED])
def test_a_readable_or_unchecked_repository_is_done(
    client: TestClient, login_as, create_project, db_session: Session, stash_access, result: str
) -> None:
    stash_access(Access(result, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    fragment = client.get(f"/projects/{project.id}/submit-checks/repository").text

    assert "submit-check--done" in fragment


def test_stash_is_asked_at_most_once_a_minute_per_link(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    fake = stash_access(Access(READABLE, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()

    for _ in range(3):
        client.get(f"/projects/{project.id}/submit-checks/repository")

    assert fake.asked == [REPO]


def test_only_the_team_can_load_the_repository_item(
    client: TestClient, login_as, create_project, db_session: Session, stash_access
) -> None:
    fake = stash_access(Access(READABLE, "pwlbot"))
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()
    login_as(REVIEWER_SUB)

    response = client.get(f"/projects/{project.id}/submit-checks/repository")

    assert response.status_code in (403, 404)
    assert fake.asked == []


def test_reviewers_and_submitted_projects_get_no_list(
    client: TestClient, login_as, create_project, submitted_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    draft = create_project(member)
    sent = submitted_project(member)
    db_session.commit()

    assert "Before you can submit" not in client.get(f"/projects/{sent.id}").text
    login_as(REVIEWER_SUB)
    assert "Before you can submit" not in client.get(f"/projects/{draft.id}").text


def test_the_edit_page_shows_it_in_the_submit_box(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    project = create_project(login_as(MEMBER_SUB))
    db_session.commit()

    page = client.get(f"/projects/{project.id}/edit").text

    assert "Before you can submit" in page
    assert page.index("Ready to send it?") < page.index("Before you can submit")
    assert "/static/js/submit-checks.js" in page


def test_looking_changes_nothing(client: TestClient, login_as, create_project, db_session: Session) -> None:
    project = create_project(login_as(MEMBER_SUB))
    db_session.commit()
    draft = project.current_revision
    before = (draft.criteria_read_at, project.status, project.updated_at)

    client.get(f"/projects/{project.id}")
    client.get(f"/projects/{project.id}/edit")

    db_session.refresh(project)
    db_session.refresh(draft)
    assert (draft.criteria_read_at, project.status, project.updated_at) == before


@pytest.mark.parametrize(
    ("kind", "says", "never_says"),
    [
        (RevisionKind.PROPOSAL, "you can still edit it while it's in review", "send another amendment"),
        # An amendment can't be edited in review, and a rejection opens no new draft.
        (RevisionKind.AMENDMENT, "your project stays approved and you can send another amendment", "in review, and if"),
    ],
)
def test_the_banner_and_the_submit_box_say_a_submit_isnt_final(
    client: TestClient, login_as, create_project, db_session: Session, kind, says: str, never_says: str
) -> None:
    project = create_project(login_as(MEMBER_SUB))
    if kind is RevisionKind.AMENDMENT:
        project.current_revision.kind = kind
        project.status = ProjectStatus.APPROVED
    db_session.commit()

    for path in (f"/projects/{project.id}", f"/projects/{project.id}/edit"):
        page = " ".join(html.unescape(client.get(path).text).split())
        assert "Submitting isn't final" in page, path
        assert says in page, path
        assert never_says not in page, path


def test_a_new_proposal_says_a_submit_isnt_final(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    assert "Submitting isn't final, so it doesn't need to be perfect" in html.unescape(client.get("/projects/new").text)


def test_a_completion_draft_says_it_can_be_submitted_again(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    project = create_project(login_as(MEMBER_SUB))
    project.current_revision.kind = RevisionKind.COMPLETION
    project.status = ProjectStatus.APPROVED
    db_session.commit()

    page = html.unescape(client.get(f"/projects/{project.id}").text)

    assert "you can edit the write-up and submit it again" in page
    assert "still edit it while it's in review" not in page
