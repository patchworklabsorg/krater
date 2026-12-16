"""HTTP-level tests for an admin's change to a team's hours (`/projects/{id}/admin-hours`). The rules are covered in
tests/services/test_compute_requests.py."""

from __future__ import annotations

import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import AuditEvent
from krater.services import compute_requests
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.factories import estimate


def test_an_admin_changes_the_hours_from_the_project_page(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    assert "Hours requested" in page.text

    response = client.post(
        f"/projects/{project.id}/admin-hours",
        data={
            "csrf_token": get_csrf_token(page.text),
            "hours": "40",
            "full_hours": "",
            "reason": "The partner asked for 40 hours.",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    revision = project.approved_revision
    db_session.refresh(revision)
    assert (revision.hours_adjusted, revision.full_hours_adjusted) == (40.0, None)
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == compute_requests.AUDIT_ADJUST))
    assert event.reason == "The partner asked for 40 hours."
    page = client.get(f"/projects/{project.id}")
    assert "Hours changed." in page.text
    assert "An admin changed the hours to 40" in page.text


def test_the_team_sees_the_changed_hours_but_has_no_form(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    project.approved_revision.hours_adjusted = 40.0
    db_session.flush()

    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}")

    assert "An admin changed the hours to 40" in page.text
    assert "Save hours" not in page.text


def test_a_change_without_a_reason_shows_the_error_by_the_field(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)

    response = client.post(
        f"/projects/{project.id}/admin-hours", data={"csrf_token": csrf, "hours": "40", "full_hours": "", "reason": ""}
    )

    assert response.status_code == 422
    assert "A reason is required." in response.text
    db_session.refresh(project.approved_revision)
    assert project.approved_revision.hours_adjusted is None


def test_hours_that_are_not_a_number_show_the_error_by_the_field(
    client: TestClient, login_as, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)

    for hours in ("lots", "nan", "inf"):
        csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
        response = client.post(
            f"/projects/{project.id}/admin-hours",
            data={"csrf_token": csrf, "hours": hours, "full_hours": "", "reason": "Partner ask."},
        )
        assert response.status_code == 422
        assert "Enter a number of hours" in response.text


def test_a_non_admin_cannot_change_the_hours(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(REVIEWER_SUB)

    page = client.get(f"/projects/{project.id}")
    assert "Save hours" not in page.text
    response = client.post(
        f"/projects/{project.id}/admin-hours",
        data={"csrf_token": get_csrf_token(page.text), "hours": "40", "full_hours": "", "reason": "x"},
    )

    assert response.status_code == 403


def test_the_form_leaves_the_teams_own_hours_blank_so_saving_one_field_keeps_the_other(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    # More digits than `:g` shows: a pre-filled, rounded copy would save as a change nobody made.
    project = approved_project(member, login_as(REVIEWER_SUB), budget_estimate=estimate(hours=12345.678))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    assert (
        'name="hours" inputmode="decimal"\n            placeholder="The team\'s 12345.7"\n            value=""'
        in page.text
    )

    response = client.post(
        f"/projects/{project.id}/admin-hours",
        data={"csrf_token": get_csrf_token(page.text), "hours": "", "full_hours": "400", "reason": "Partner ask."},
        follow_redirects=False,
    )

    assert response.status_code == 303
    revision = project.approved_revision
    db_session.refresh(revision)
    assert (revision.hours_adjusted, revision.full_hours_adjusted) == (None, 400.0)
    assert revision.poc_hours == 12345.678


def test_an_admin_on_the_team_is_refused(client: TestClient, login_as, approved_project) -> None:
    admin = login_as(ADMIN_SUB)
    project = approved_project(admin, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)

    page = client.get(f"/projects/{project.id}")
    assert "Save hours" not in page.text
    response = client.post(
        f"/projects/{project.id}/admin-hours",
        data={"csrf_token": get_csrf_token(page.text), "hours": "40", "full_hours": "", "reason": "Mine."},
    )

    assert response.status_code == 403
