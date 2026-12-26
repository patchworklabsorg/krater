"""What keeps a member from losing work: drafts two people edit, sign-ins that run out, drafts started by mistake."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from shutil import which

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import ProjectRevision, ProjectStatus, RevisionKind
from krater.services import projects as project_service
from tests.conftest import MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for

HTML = {"Accept": "text/html"}
SCRIPT = Path("krater/web/static/js/forms.js")


def _version(page: str) -> str:
    return re.search(r'name="draft_version" value="([0-9a-f]+)"', page)[1]


def test_a_save_over_a_teammates_change_is_shown_not_saved(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    page = client.get(f"/projects/{project.id}/edit").text
    project_service.update_draft(db_session, actor_for(member), project=project, summary="From another tab")
    db_session.commit()
    form = {"csrf_token": get_csrf_token(page), "title": "Mine", "write_up": "Mine", "poc_budget": "10"}

    refused = client.post(f"/projects/{project.id}/edit", data={**form, "draft_version": _version(page)})

    assert refused.status_code == 409
    assert "Someone else changed this draft" in refused.text
    assert 'value="Mine"' in refused.text
    db_session.refresh(project)
    assert project.title != "Mine"

    saved = client.post(
        f"/projects/{project.id}/edit",
        data={**form, "draft_version": _version(refused.text)},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    db_session.refresh(project)
    assert project.title == "Mine"


def test_errors_dont_reset_the_version_a_form_started_from(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    page = client.get(f"/projects/{project.id}/edit").text
    version = _version(page)
    project_service.update_draft(db_session, actor_for(member), project=project, summary="From another tab")
    db_session.commit()

    again = client.post(
        f"/projects/{project.id}/edit",
        data={"csrf_token": get_csrf_token(page), "title": "Mine", "poc_budget": "lots", "draft_version": version},
    )

    assert again.status_code == 422
    assert _version(again.text) == version
    assert "data-unsaved" in again.text


def test_the_completion_form_saves_and_submits_in_one_step(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    reviewer = login_as(REVIEWER_SUB)
    member = login_as(MEMBER_SUB)
    project = approved_project(member, reviewer)
    project_service.start_completion(db_session, actor_for(member), project=project)
    db_session.commit()
    page = client.get(f"/projects/{project.id}/edit").text

    response = client.post(
        f"/projects/{project.id}/edit",
        data={
            "csrf_token": get_csrf_token(page),
            "draft_version": _version(page),
            "title": "Rover",
            "write_up": "It works.",
            "form_action": "submit",
        },
        follow_redirects=False,
    )

    assert response.headers["location"] == f"/projects/{project.id}"
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_COMPLETION_REVIEW
    assert project.current_revision.write_up == "It works."


def test_a_completion_that_cant_be_submitted_is_still_saved(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    reviewer = login_as(REVIEWER_SUB)
    member = login_as(MEMBER_SUB)
    project = approved_project(member, reviewer)
    project_service.start_completion(db_session, actor_for(member), project=project)
    db_session.commit()
    page = client.get(f"/projects/{project.id}/edit").text

    response = client.post(
        f"/projects/{project.id}/edit",
        data={"csrf_token": get_csrf_token(page), "title": "New name", "write_up": " ", "form_action": "submit"},
    )

    assert response.status_code == 422
    assert "Your draft is saved, but it isn&#39;t submitted yet." in response.text
    db_session.refresh(project)
    assert (project.title, project.status) == ("New name", ProjectStatus.APPROVED)


def test_a_draft_started_by_mistake_can_be_discarded(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    reviewer = login_as(REVIEWER_SUB)
    member = login_as(MEMBER_SUB)
    project = approved_project(member, reviewer)
    db_session.commit()
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
    client.post(f"/projects/{project.id}/amend", data={"csrf_token": csrf})
    assert "Discard draft" in client.get(f"/projects/{project.id}/edit").text

    page = client.post(f"/projects/{project.id}/discard-draft", data={"csrf_token": csrf})

    assert "Draft discarded" in page.text
    assert "Start completion" in page.text
    kinds = db_session.scalars(sa.select(ProjectRevision.kind).where(ProjectRevision.project_id == project.id)).all()
    assert kinds == [RevisionKind.PROPOSAL]


def test_someone_outside_the_team_cant_discard_a_draft(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    reviewer = login_as(REVIEWER_SUB)
    member = login_as(MEMBER_SUB)
    project = approved_project(member, reviewer)
    project_service.start_amendment(db_session, actor_for(member), project=project)
    db_session.commit()
    login_as(OTHER_MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)

    response = client.post(f"/projects/{project.id}/discard-draft", data={"csrf_token": csrf})

    assert response.status_code in (403, 404)
    db_session.refresh(project)
    assert project.current_revision.kind is RevisionKind.AMENDMENT


def test_the_draft_of_a_new_proposal_has_nothing_to_go_back_to(client: TestClient, login_as, create_project) -> None:
    project = create_project(login_as(MEMBER_SUB))
    assert "Discard draft" not in client.get(f"/projects/{project.id}/edit").text


@pytest.mark.parametrize(
    ("referer", "back_to"),
    [
        ("http://testserver/projects/new?from=home", "%2Fprojects%2Fnew%3Ffrom%3Dhome"),
        ("http://evil.example/projects/new", "%2F"),
        ("", "%2F"),
    ],
)
def test_a_form_sent_after_the_sign_in_ran_out_goes_to_sign_in_and_back(
    client: TestClient, referer: str, back_to: str
) -> None:
    response = client.post(
        "/projects/new",
        data={"csrf_token": "old", "title": "Rover"},
        headers={**HTML, "Referer": referer},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/login?next={back_to}"


def test_a_script_whose_sign_in_ran_out_gets_a_plain_refusal(client: TestClient) -> None:
    response = client.post("/pricing/estimate", data={"csrf_token": "old"}, headers={"Accept": "application/json"})
    assert response.status_code == 403


@pytest.mark.parametrize("token", ["wrong", "wröng"])
def test_a_page_from_an_older_sign_in_says_to_reload(client: TestClient, login_as, token: str) -> None:
    login_as(MEMBER_SUB)
    client.get("/projects/new")
    response = client.post("/projects/new", data={"csrf_token": token}, headers=HTML)
    assert response.status_code == 403
    assert "Go back, reload it and try again" in response.text


def test_text_postgres_cant_store_is_refused_not_an_error(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    response = client.post(
        "/projects/new",
        data={"csrf_token": csrf, "title": "Ro\x00ver", "write_up": "x", "poc_budget": "10"},
        headers=HTML,
    )
    assert response.status_code == 400
    assert "Not saved" in response.text


def test_every_page_loads_the_form_script(client: TestClient) -> None:
    assert "/static/js/forms.js" in client.get("/").text


@pytest.mark.skipif(which("node") is None, reason="needs Node to parse the script")
def test_the_form_script_parses() -> None:
    subprocess.run(["node", "--check", str(SCRIPT)], check=True, capture_output=True)
