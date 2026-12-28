"""Reviewers editing a submitted application on the web (`/projects/{id}/application/edit`)."""

from __future__ import annotations

import re

import pytest

from krater.services import slack_notify
from krater.services.application_edits import TITLE_MAX_CHARS
from krater.slack.fake import FakeSlackClient
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token


@pytest.fixture
def deferred(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(
        "krater.web.routers.projects.slack_post_application_edit.defer", lambda **kwargs: calls.append(kwargs)
    )
    return calls


def _form(page: str, project, **changes) -> dict:
    data = {
        "csrf_token": get_csrf_token(page),
        "title": project.title,
        "repo_url": project.repo_url or "",
        "summary": "A small rover that maps caves.",
        "experience": "I build robots.",
        "write_up": project.current_revision.write_up,
        "affiliation": "none",
        "affiliation_detail": "",
        "compute_use": "Training a mapping model.",
        "training_data": "Cave scans we took ourselves.",
        "open_source_obstacles": "",
        "links": "",
        "reason": "",
    }
    return {**data, **changes}


def test_a_reviewer_edits_the_submitted_application(client, login_as, submitted_project, db_session, deferred):
    project = submitted_project(login_as(MEMBER_SUB))
    login_as(REVIEWER_SUB)
    detail = client.get(f"/projects/{project.id}").text
    assert f'href="/projects/{project.id}/application/edit"' in detail

    page = client.get(f"/projects/{project.id}/application/edit")
    assert page.status_code == 200
    assert "Why you're changing it" in page.text

    response = client.post(
        f"/projects/{project.id}/application/edit",
        data=_form(page.text, project, compute_use="Fine-tuning a mapping model.", reason="Clearer for the funder."),
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(project.current_revision)
    assert project.current_revision.compute_use == "Fine-tuning a mapping model."
    assert deferred == [
        {
            "project_id": str(project.id),
            "actor_sub": REVIEWER_SUB,
            "change": f"Edited revision {project.current_revision.number}'s application: How the compute is used.",
            "reason": "Clearer for the funder.",
        }
    ]
    shown = client.get(f"/projects/{project.id}").text
    assert "How the compute is used" in shown and "Clearer for the funder." in shown


def test_the_title_may_be_as_long_as_the_teams_form_allows(client, login_as, submitted_project) -> None:
    project = submitted_project(login_as(MEMBER_SUB))
    login_as(REVIEWER_SUB)

    page = client.get(f"/projects/{project.id}/application/edit").text

    title = re.search(r'<input[^>]*name="title"[^>]*>', page)[0]
    assert f'maxlength="{TITLE_MAX_CHARS}"' in title


def test_a_change_without_a_reason_is_refused(client, login_as, submitted_project, db_session, deferred):
    project = submitted_project(login_as(MEMBER_SUB))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}/application/edit").text

    response = client.post(
        f"/projects/{project.id}/application/edit",
        data=_form(page, project, summary="A rover."),
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert "Say why you&#39;re changing it" in response.text or "Say why you're changing it" in response.text
    db_session.refresh(project.current_revision)
    assert project.current_revision.summary == "A small rover that maps caves."
    assert deferred == []


def test_the_team_cant_edit_its_submitted_application_here(client, login_as, submitted_project):
    project = submitted_project(login_as(MEMBER_SUB))

    assert client.get(f"/projects/{project.id}/application/edit").status_code == 403
    page = client.get(f"/projects/{project.id}").text
    assert f"/projects/{project.id}/application/edit" not in page


def test_a_draft_has_no_application_to_edit(client, login_as, create_project):
    project = create_project(login_as(MEMBER_SUB))
    login_as(REVIEWER_SUB)

    response = client.get(f"/projects/{project.id}/application/edit", follow_redirects=False)

    assert response.status_code in (303, 403, 404)  # a reviewer may not even see a draft


def test_the_channel_is_told() -> None:
    slack = FakeSlackClient()

    class _Project:
        slack_channel_id = "C123"
        title = "Rover <script>"

    slack_notify.post_application_edit(
        slack,
        project=_Project(),
        actor_name="Rae Reviewer",
        change="Edited revision 1's application: Title.",
        reason="Typo.",
    )

    [((channel, _ts), message)] = slack.messages.items()
    assert channel == "C123"
    assert "&lt;script&gt;" in message["blocks"][0]["text"]["text"]
    assert "Rae Reviewer edited the application" in message["text"]
    assert "Reason: Typo." in message["text"]
