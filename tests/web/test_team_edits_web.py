"""The team editing its proposal while it waits for review (`krater.services.team_edits`, issue #124): every answer
and the budget, approvals standing, a note for reviewers, a record on the page and a post in the channel."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import (
    ApprovalPolicy,
    ApprovalStage,
    AuditEvent,
    Project,
    ProjectStatus,
    ReviewDecision,
    ReviewSource,
)
from krater.services import projects as project_service
from krater.services import team_edits
from krater.stash.access import NEEDS_ACCESS, Access
from krater.web.routers.projects import get_stash_access
from tests.conftest import MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.factories import gpu_price
from tests.web.conftest import actor_for
from tests.web.test_application_form import ANSWERS


@pytest.fixture
def deferred(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(
        "krater.web.routers.projects.slack_post_application_edit.defer", lambda **kwargs: calls.append(kwargs)
    )
    return calls


@pytest.fixture
def in_review(client: TestClient, login_as, db_session: Session):
    """A proposal made through the team's form (so it has real estimates), submitted by `MEMBER_SUB`."""

    def _make() -> Project:
        gpu_price(db_session)
        member = login_as(MEMBER_SUB)
        csrf = get_csrf_token(client.get("/projects/new").text)
        response = client.post("/projects/new", data={"csrf_token": csrf, **ANSWERS}, follow_redirects=False)
        project = db_session.get(Project, response.headers["location"].removeprefix("/projects/"))
        project_service.submit(db_session, actor_for(member), project=project, criteria_read=True)
        db_session.commit()
        return project

    return _make


def _post(client: TestClient, project: Project, **changes):
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit-in-review").text)
    return client.post(
        f"/projects/{project.id}/edit-in-review",
        data={"csrf_token": csrf, **ANSWERS, "note": "", **changes},
        follow_redirects=False,
    )


def test_the_team_edits_its_answers_in_review(client, in_review, db_session: Session, deferred) -> None:
    project = in_review()
    detail = client.get(f"/projects/{project.id}").text
    assert f'href="/projects/{project.id}/edit-in-review"' in detail
    page = client.get(f"/projects/{project.id}/edit-in-review")
    assert page.status_code == 200
    assert "Edit your application" in page.text and "Reviewers are already reading this" in page.text

    response = _post(client, project, compute_use="Fine-tuning the mapping model.", note="Clearer compute plan.")

    assert response.status_code == 303
    db_session.refresh(project)
    revision = project.current_revision
    db_session.refresh(revision)
    assert project.status is ProjectStatus.PENDING_REVIEW
    assert revision.compute_use == "Fine-tuning the mapping model."
    assert deferred == [
        {
            "project_id": str(project.id),
            "actor_sub": MEMBER_SUB,
            "change": f"The team edited revision {revision.number}'s application, in review: How the compute is used.",
            "reason": "Clearer compute plan.",
        }
    ]
    event = db_session.scalar(sa.select(AuditEvent).where(AuditEvent.action == "team_edit_application"))
    assert event.payload["changes"]["compute_use"]["after"] == "Fine-tuning the mapping model."
    shown = client.get(f"/projects/{project.id}").text
    assert "(team)" in shown and "Clearer compute plan." in shown


def test_the_team_can_change_its_budget_and_the_channel_is_told(
    client, in_review, db_session: Session, deferred
) -> None:
    project = in_review()
    before = project.current_revision.budget_requested_cents

    response = _post(client, project, poc_hours="80", note="Doubled the proof of concept's hours.")

    assert response.status_code == 303
    revision = project.current_revision
    db_session.refresh(revision)
    assert revision.budget_requested_cents == 2 * before
    change = deferred[0]["change"]
    assert "Amount asked for $40.00 → $80.00" in change
    assert "grants the new amount" in change


def test_approvals_given_so_far_stand(client, in_review, db_session: Session, weave_stub, login_as, deferred) -> None:
    db_session.add(ApprovalPolicy(stage=ApprovalStage.PROPOSAL, min_approvals=2))
    project = in_review()
    reviewer = login_as(REVIEWER_SUB)
    project_service.record_review(
        db_session,
        actor_for(reviewer),
        revision=project.current_revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave_stub,
    )
    db_session.commit()
    login_as(MEMBER_SUB)

    response = _post(client, project, summary="A rover that maps caves, now underwater too.", note="Scope")
    assert response.status_code == 303

    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW
    assert len(project.current_revision.reviews) == 1


def test_a_note_is_needed_and_the_application_must_stay_complete(client, in_review, db_session, deferred) -> None:
    project = in_review()

    no_note = _post(client, project, summary="Another summary.")
    emptied = _post(client, project, write_up="", note="Removed it.")

    assert no_note.status_code == 422 and "Say in a line what you changed" in no_note.text
    assert "Not saved: fix what" in no_note.text
    assert emptied.status_code == 422
    revision = project.current_revision
    db_session.refresh(revision)
    assert revision.summary == ANSWERS["summary"]
    assert revision.write_up == ANSWERS["write_up"]
    assert deferred == []


def test_nothing_changed_posts_nothing(client, in_review, deferred) -> None:
    project = in_review()

    response = _post(client, project)

    assert response.status_code == 303
    assert deferred == []


def test_a_new_repository_stash_cant_read_is_refused(client, in_review, db_session, deferred) -> None:
    project = in_review()
    client.app.dependency_overrides[get_stash_access] = lambda: _NeedsAccess()

    response = _post(client, project, repo_url="https://github.com/someone/private", note="Added the repo.")

    assert response.status_code == 422
    assert "invite pwlbot" in response.text
    db_session.refresh(project)
    assert project.repo_url is None


class _NeedsAccess:
    def result(self, url: str) -> Access:
        return Access(NEEDS_ACCESS, "pwlbot")

    def close(self) -> None:
        pass


def test_only_the_team_and_only_in_review(client, in_review, login_as, create_project, db_session) -> None:
    project = in_review()
    login_as(REVIEWER_SUB)
    assert client.get(f"/projects/{project.id}/edit-in-review").status_code in (403, 404)
    login_as(OTHER_MEMBER_SUB)
    assert client.get(f"/projects/{project.id}/edit-in-review").status_code in (403, 404)

    draft = create_project(login_as(MEMBER_SUB))
    db_session.commit()
    assert client.get(f"/projects/{draft.id}/edit-in-review", follow_redirects=False).status_code == 303
    assert not team_edits.can_edit(actor_for(login_as(MEMBER_SUB)), draft)
    assert "/edit-in-review" not in client.get(f"/projects/{draft.id}").text
