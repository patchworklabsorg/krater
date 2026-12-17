"""HTTP-level tests for an admin's changes to a team's compute (`/projects/{id}/admin-compute`) and the change log on
the project page. The rules are covered in tests/services/test_compute_requests.py. Answers are edited on their own
page: tests/web/test_application_edits_web.py."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.services import compute_requests
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.factories import estimate

COMPUTE_BLANK = {
    "poc_gpu": "",
    "poc_gpu_count": "",
    "poc_cpu_cores": "",
    "poc_memory_gb": "",
    "poc_instances": "",
    "poc_hours": "",
    "full_gpu": "",
    "full_gpu_count": "",
    "full_cpu_cores": "",
    "full_memory_gb": "",
    "full_instances": "",
    "full_hours": "",
}


def test_an_admin_changes_the_compute_from_the_project_page(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    assert "Compute requested" in page.text

    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={
            "csrf_token": get_csrf_token(page.text),
            **COMPUTE_BLANK,
            "poc_gpu_count": "2",
            "poc_hours": "40",
            "reason": "The partner asked for 40 hours on two cards.",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    revision = project.approved_revision
    db_session.refresh(revision)
    assert revision.estimate_adjusted == {"accelerator_count": 2, "hours": 40.0}
    assert revision.full_estimate_adjusted is None
    page = client.get(f"/projects/{project.id}")
    assert "Compute changed." in page.text
    assert "An admin changed it to 2× RTX4090 for 40 hours" in page.text
    assert "The partner asked for 40 hours on two cards." in page.text  # the change log


def test_an_admin_makes_a_gpu_estimate_cpu_only_from_the_project_page(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    assert '<option value="CPU only">CPU only</option>' in page.text
    assert "/static/js/admin-compute.js" in page.text

    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={
            "csrf_token": get_csrf_token(page.text),
            **COMPUTE_BLANK,
            "poc_gpu": "CPU only",
            "poc_cpu_cores": "1",
            "poc_memory_gb": "2",
            "poc_instances": "500",
            "reason": "The team's work is CPU only.",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    page = client.get(f"/projects/{project.id}")
    assert "An admin changed it to CPU only, 500 instances of 1 core, 2 GB RAM each for 10 hours" in page.text


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("poc_hours", "lots", "Enter a number"),
        ("poc_hours", "nan", "Enter a number"),
        ("poc_gpu_count", "1.5", "Enter a whole number"),
        ("poc_hours", "0", "Enter hours above 0"),
        ("poc_gpu_count", "1e2000000", "too large"),
        ("poc_hours", "1e2000000", "too large"),
    ],
)
def test_a_bad_compute_value_shows_the_error_by_the_field(
    client: TestClient, login_as, approved_project, field: str, value: str, message: str
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)

    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={"csrf_token": csrf, **COMPUTE_BLANK, field: value, "reason": "Partner ask."},
    )

    assert response.status_code == 422
    assert message in response.text


def test_a_compute_change_without_a_reason_is_refused(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)

    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={"csrf_token": csrf, **COMPUTE_BLANK, "poc_hours": "40", "reason": ""},
    )

    assert response.status_code == 422
    assert "A reason is required." in response.text
    db_session.refresh(project.approved_revision)
    assert project.approved_revision.estimate_adjusted is None


def test_the_compute_form_leaves_the_teams_values_blank_so_saving_one_keeps_the_others(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    # More digits than `:g` shows: a pre-filled, rounded copy would save as a change nobody made.
    project = approved_project(member, login_as(REVIEWER_SUB), budget_estimate=estimate(hours=12345.678))
    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    hours_input = re.search(r'<input[^>]*name="poc_hours"[^>]*>', page.text, re.S).group(0)
    assert "The team's 12345.7" in hours_input
    assert 'value=""' in hours_input

    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={"csrf_token": get_csrf_token(page.text), **COMPUTE_BLANK, "full_hours": "400", "reason": "Partner."},
        follow_redirects=False,
    )

    assert response.status_code == 303
    revision = project.approved_revision
    db_session.refresh(revision)
    assert (revision.estimate_adjusted, revision.full_estimate_adjusted) == (None, {"hours": 400.0})
    assert revision.poc_ask["hours"] == 12345.678


def test_the_team_sees_the_change_log_and_another_member_does_not(
    client: TestClient, login_as, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
    client.post(
        f"/projects/{project.id}/admin-compute",
        data={"csrf_token": csrf, **COMPUTE_BLANK, "poc_hours": "40", "reason": "Asked for 40 hours."},
    )

    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}")
    assert "Compute changes" in page.text
    assert "Asked for 40 hours." in page.text
    assert "Save compute" not in page.text

    login_as(OTHER_MEMBER_SUB)
    page = client.get(f"/projects/{project.id}")
    if page.status_code == 200:
        assert "Asked for 40 hours." not in page.text


def test_a_non_admin_cannot_change_the_compute(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(REVIEWER_SUB)

    page = client.get(f"/projects/{project.id}")
    assert "Save compute" not in page.text
    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={"csrf_token": get_csrf_token(page.text), **COMPUTE_BLANK, "poc_hours": "40", "reason": "x"},
    )

    assert response.status_code == 403


def test_an_admin_on_the_team_is_refused(client: TestClient, login_as, approved_project) -> None:
    admin = login_as(ADMIN_SUB)
    project = approved_project(admin, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)

    page = client.get(f"/projects/{project.id}")
    assert "Save compute" not in page.text
    response = client.post(
        f"/projects/{project.id}/admin-compute",
        data={"csrf_token": get_csrf_token(page.text), **COMPUTE_BLANK, "poc_hours": "40", "reason": "Mine."},
    )

    assert response.status_code == 403


def test_the_audit_action_names_are_stable() -> None:
    # The change log reads these back from the audit log, so renaming one hides the old changes.
    assert compute_requests.AUDIT_ADJUST == "admin_adjust_compute"
