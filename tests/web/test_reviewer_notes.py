"""HTTP-level tests for the reviewer notes on a project's page (`/projects/{id}/reviewer-notes`). The rules are covered
in tests/services/test_reviewer_notes.py."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token


def test_a_reviewer_writes_both_notes_from_the_project_page(
    client: TestClient, login_as, submitted_project, db_session: Session
) -> None:
    project = submitted_project(login_as(MEMBER_SUB))
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}")
    assert "Reviewer notes" in page.text

    response = client.post(
        f"/projects/{project.id}/reviewer-notes",
        data={
            "csrf_token": get_csrf_token(page.text),
            "reviewer_notes": "Ask about the dataset.",
            "ospool_notes": "Good fit for OSPool.",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert (project.reviewer_notes, project.ospool_notes) == ("Ask about the dataset.", "Good fit for OSPool.")
    page = client.get(f"/projects/{project.id}")
    assert "Reviewer notes saved." in page.text
    assert "Ask about the dataset." in page.text
    assert "Good fit for OSPool." in page.text


def test_the_team_never_sees_the_notes_and_may_not_save_them(
    client: TestClient, login_as, submitted_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)
    project.reviewer_notes = "Internal: shaky budget."
    project.ospool_notes = "For OSPool: promising."
    db_session.flush()

    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}")
    assert page.status_code == 200
    assert "Reviewer notes" not in page.text
    assert "shaky budget" not in page.text
    assert "promising" not in page.text

    response = client.post(
        f"/projects/{project.id}/reviewer-notes",
        data={"csrf_token": get_csrf_token(page.text), "reviewer_notes": "mine now", "ospool_notes": ""},
        follow_redirects=False,
    )
    assert response.status_code == 403
    db_session.refresh(project)
    assert project.reviewer_notes == "Internal: shaky budget."


def test_a_note_over_the_limit_keeps_what_was_typed(
    client: TestClient, login_as, submitted_project, db_session: Session
) -> None:
    project = submitted_project(login_as(MEMBER_SUB))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")

    response = client.post(
        f"/projects/{project.id}/reviewer-notes",
        data={"csrf_token": get_csrf_token(page.text), "reviewer_notes": "Keep me.", "ospool_notes": "x" * 10_001},
    )

    assert response.status_code == 422
    assert "Keep me." in response.text
    assert "Keep it under 10,000 characters." in response.text
    db_session.refresh(project)
    assert project.reviewer_notes == ""
