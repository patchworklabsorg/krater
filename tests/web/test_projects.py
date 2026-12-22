"""HTTP-level tests for /projects/*: creation, viewing, editing, and the contextual action forms.

The service layer's rules are already covered in tests/services; these focus on routing, auth wiring,
CSRF, and how domain errors map to responses.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import ProjectStatus, SpendSnapshot, SpendSource
from krater.services import projects as project_service
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for

# --------------------------------------------------------------------------------------------------
# /projects/new
# --------------------------------------------------------------------------------------------------


def test_get_new_project_form_requires_sign_in(client: TestClient) -> None:
    response = client.get("/projects/new", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_a_member_who_lost_ganymede_membership_cannot_create(client: TestClient, login_as, revoke_membership) -> None:
    """A *previously* signed-in member whose account Weave no longer lets use Krater: exactly what
    `fresh_actor` re-checks on every request."""
    member = login_as(MEMBER_SUB)
    revoke_membership(member)

    response = client.get("/projects/new")

    assert response.status_code == 403


def test_member_can_create_a_project(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "repo_url": "https://github.com/x/rover",
            "write_up": "A rover.",
            "poc_budget": "1,234.50",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    project_id = uuid.UUID(response.headers["location"].removeprefix("/projects/"))
    project = project_service.get_project(db_session, project_id=project_id)
    assert project.title == "Rover"
    assert project.current_revision.budget_requested_cents == 123_450
    assert project.status is ProjectStatus.DRAFT


def test_create_project_rejects_an_invalid_budget(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/projects/new",
        data={"csrf_token": csrf, "title": "X", "write_up": "Y", "poc_budget": "not-a-number"},
    )

    assert response.status_code == 422
    assert "valid dollar amount" in response.text


def test_create_project_without_csrf_fails(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    response = client.post("/projects/new", data={"title": "X", "write_up": "Y", "poc_budget": "10"})

    assert response.status_code == 403


# --------------------------------------------------------------------------------------------------
# /projects/{id}: visibility
# --------------------------------------------------------------------------------------------------


def test_submitter_can_view_their_own_project(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Mine")

    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Mine" in response.text


def test_member_cannot_view_another_members_project(client: TestClient, login_as, create_project) -> None:
    other = login_as(OTHER_MEMBER_SUB)
    other_project = create_project(other, title="Theirs")

    login_as(MEMBER_SUB)
    response = client.get(f"/projects/{other_project.id}")

    assert response.status_code == 404


def test_reviewer_can_view_any_project(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Reviewable")

    login_as(REVIEWER_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Reviewable" in response.text


def test_admin_can_view_any_project(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Adminable")

    login_as(ADMIN_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200


def test_unknown_project_is_404(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    response = client.get(f"/projects/{uuid.uuid4()}")

    assert response.status_code == 404


# --------------------------------------------------------------------------------------------------
# /projects/{id}/edit
# --------------------------------------------------------------------------------------------------


def test_submitter_can_edit_and_save_their_draft(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Original")

    edit_form = client.get(f"/projects/{project.id}/edit")
    assert edit_form.status_code == 200
    csrf = get_csrf_token(edit_form.text)

    response = client.post(
        f"/projects/{project.id}/edit",
        data={
            "csrf_token": csrf,
            "title": "Updated",
            "repo_url": "",
            "write_up": "Updated write-up.",
            "poc_budget": "500",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.title == "Updated"
    assert project.current_revision.budget_requested_cents == 50_000


def test_blanking_the_repo_link_clears_it(client: TestClient, login_as, create_project, db_session: Session) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Linked")
    project.repo_url = "https://github.com/x/rover"
    db_session.commit()
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)

    response = client.post(
        f"/projects/{project.id}/edit",
        data={"csrf_token": csrf, "title": "Linked", "repo_url": "", "write_up": "W.", "poc_budget": "500"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.repo_url is None


def test_reviewer_cannot_edit_someone_elses_draft(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)

    login_as(REVIEWER_SUB)
    response = client.get(f"/projects/{project.id}/edit")

    assert response.status_code == 403


# --------------------------------------------------------------------------------------------------
# submit / amend / complete / withdraw
# --------------------------------------------------------------------------------------------------


def test_submit_happy_path(client: TestClient, login_as, create_project, db_session: Session) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="T", write_up="W", budget_requested_cents=100)

    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(
        f"/projects/{project.id}/submit", data={"csrf_token": csrf, "criteria_read": "yes"}, follow_redirects=False
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_submit_with_missing_fields_rerenders_the_edit_form(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="", write_up="", budget_requested_cents=0)

    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(f"/projects/{project.id}/submit", data={"csrf_token": csrf, "criteria_read": "yes"})

    assert response.status_code == 422
    assert "Explain the project." in response.text
    assert "Requested budget must be greater than zero." in response.text


def test_submit_without_csrf_fails(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)

    response = client.post(f"/projects/{project.id}/submit", data={})

    assert response.status_code == 403


def test_amend_then_complete_then_withdraw_are_hidden_and_gated_correctly(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)

    login_as(MEMBER_SUB)
    detail = client.get(f"/projects/{project.id}")
    assert "Start amendment" in detail.text
    assert "Start completion" in detail.text

    csrf = get_csrf_token(detail.text)
    amend_response = client.post(f"/projects/{project.id}/amend", data={"csrf_token": csrf}, follow_redirects=False)
    assert amend_response.status_code == 303
    assert amend_response.headers["location"] == f"/projects/{project.id}/edit"

    # A second amend attempt while a draft is already in progress is an InvalidState -> flash+redirect.
    second_attempt = client.post(f"/projects/{project.id}/amend", data={"csrf_token": csrf}, follow_redirects=False)
    assert second_attempt.status_code == 303
    assert second_attempt.headers["location"] == f"/projects/{project.id}"
    followed = client.get(second_attempt.headers["location"])
    assert "already has a draft" in followed.text

    withdraw_csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
    withdraw_response = client.post(
        f"/projects/{project.id}/withdraw", data={"csrf_token": withdraw_csrf}, follow_redirects=False
    )
    assert withdraw_response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.WITHDRAWN


# --------------------------------------------------------------------------------------------------
# Reviewer action: /projects/{id}/review
# --------------------------------------------------------------------------------------------------


def test_reviewer_can_approve(client: TestClient, login_as, submitted_project, db_session: Session) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)

    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(
        f"/projects/{project.id}/review", data={"csrf_token": csrf, "decision": "approve"}, follow_redirects=False
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED


def test_reject_without_a_reason_rerenders_with_a_field_error(client: TestClient, login_as, submitted_project) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)

    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(f"/projects/{project.id}/review", data={"csrf_token": csrf, "decision": "reject"})

    assert response.status_code == 422
    assert "reason" in response.text.lower()


def test_non_reviewer_cannot_record_a_review(client: TestClient, login_as, submitted_project) -> None:
    """The submitter here is a plain member (not a reviewer at all)."""
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)

    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(f"/projects/{project.id}/review", data={"csrf_token": csrf, "decision": "approve"})

    assert response.status_code == 403


def test_submitter_who_is_a_reviewer_cannot_approve_their_own_project(
    client: TestClient, login_as, submitted_project
) -> None:
    """`REVIEWER_SUB` is both a member and a reviewer -- submitting their own project must still be
    blocked by the self-review rule specifically (not just the "not a reviewer" rule)."""
    reviewer = login_as(REVIEWER_SUB)
    project = submitted_project(reviewer)

    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(f"/projects/{project.id}/review", data={"csrf_token": csrf, "decision": "approve"})

    assert response.status_code == 403


def test_review_without_csrf_fails(client: TestClient, login_as, submitted_project) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)

    login_as(REVIEWER_SUB)
    response = client.post(f"/projects/{project.id}/review", data={"decision": "approve"})

    assert response.status_code == 403


# --------------------------------------------------------------------------------------------------
# Admin actions
# --------------------------------------------------------------------------------------------------


def test_admin_can_decide_and_adjust_budget(
    client: TestClient, login_as, submitted_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)

    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    decide_response = client.post(
        f"/projects/{project.id}/admin-decide",
        data={"csrf_token": csrf, "decision": "approve", "reason": "Looks good."},
        follow_redirects=False,
    )
    assert decide_response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED

    budget_csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
    budget_response = client.post(
        f"/projects/{project.id}/admin-budget",
        data={"csrf_token": budget_csrf, "amount": "50.00", "reason": "Bonus credit."},
        follow_redirects=False,
    )
    assert budget_response.status_code == 303
    from krater.services import budget as budget_service

    assert budget_service.ceiling_cents(db_session, project) == 15_000


def test_non_admin_cannot_adjust_budget(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)

    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(
        f"/projects/{project.id}/admin-budget", data={"csrf_token": csrf, "amount": "50.00", "reason": "x"}
    )

    assert response.status_code == 403


def test_admin_budget_without_csrf_fails(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)

    login_as(ADMIN_SUB)
    response = client.post(f"/projects/{project.id}/admin-budget", data={"amount": "50.00", "reason": "x"})

    assert response.status_code == 403


def test_admin_reclaim_requires_a_reason(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)

    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    csrf = get_csrf_token(page.text)
    response = client.post(
        f"/projects/{project.id}/admin-reclaim", data={"csrf_token": csrf, "amount": "10.00", "reason": ""}
    )

    assert response.status_code == 422
    assert "reason" in response.text.lower()


def test_admin_reclaim_past_the_spend_shows_whats_unspent(
    client: TestClient, login_as, approved_project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))  # $100.00
    db_session.add(
        SpendSnapshot(project_id=project.id, estimated_spend_cents=7_500, source=SpendSource.SKYPILOT_COST_REPORT)
    )
    db_session.flush()

    login_as(ADMIN_SUB)
    page = client.get(f"/projects/{project.id}")
    assert "Up to $25.00 is unspent." in page.text
    response = client.post(
        f"/projects/{project.id}/admin-reclaim",
        data={"csrf_token": get_csrf_token(page.text), "amount": "30.00", "reason": "Stalled."},
    )

    assert response.status_code == 422
    assert "At most $25.00 is unspent" in response.text


# --------------------------------------------------------------------------------------------------
# Bad links and out-of-range budgets come back as field errors, never a 500
# --------------------------------------------------------------------------------------------------


def test_create_project_rejects_a_non_http_repo_link_as_a_field_error(
    client: TestClient, login_as, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)

    response = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Keep me",
            "repo_url": "ssh://git@example.com/x.git",
            "write_up": "Typed text that must survive.",
            "poc_budget": "10",
        },
    )

    assert response.status_code == 422
    assert "Enter a full http:// or https:// URL." in response.text
    assert "Typed text that must survive." in response.text
    assert project_service.list_projects_for_user(db_session, user_id=member.id) == []


def test_edit_rejects_a_non_http_repo_link_as_a_field_error(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)

    response = client.post(
        f"/projects/{project.id}/edit",
        data={
            "csrf_token": csrf,
            "title": "T",
            "repo_url": "javascript:alert(1)",
            "write_up": "W",
            "poc_budget": "1",
        },
    )

    assert response.status_code == 422
    assert "Enter a full http:// or https:// URL." in response.text


def test_create_project_rejects_a_budget_past_the_maximum(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)

    response = client.post(
        "/projects/new",
        data={"csrf_token": csrf, "title": "Big", "write_up": "W", "poc_budget": "21,474,836.48"},
    )

    assert response.status_code == 422
    assert "Enter an amount up to $1,000,000.00." in response.text


def test_admin_budget_rejects_zero_and_huge_amounts(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    login_as(ADMIN_SUB)

    for amount, message in (("0", "other than zero"), ("99999999", "up to $1,000,000.00")):
        csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
        response = client.post(
            f"/projects/{project.id}/admin-budget", data={"csrf_token": csrf, "amount": amount, "reason": "x"}
        )
        assert response.status_code == 422
        assert message in response.text


# --------------------------------------------------------------------------------------------------
# Admins can't decide or add budget to their own project
# --------------------------------------------------------------------------------------------------


def test_an_admin_gets_no_decide_form_on_their_own_project(client: TestClient, login_as, submitted_project) -> None:
    admin = login_as(ADMIN_SUB)
    project = submitted_project(admin)

    page = client.get(f"/projects/{project.id}")

    assert "Admin approve" not in page.text
    assert "another admin has to decide it" in page.text

    response = client.post(
        f"/projects/{project.id}/admin-decide",
        data={"csrf_token": get_csrf_token(page.text), "decision": "approve", "reason": "Mine."},
    )
    assert response.status_code == 403


def test_an_admin_cannot_add_budget_to_their_own_project(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    admin = login_as(ADMIN_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(admin, reviewer)
    login_as(ADMIN_SUB)

    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
    response = client.post(
        f"/projects/{project.id}/admin-budget", data={"csrf_token": csrf, "amount": "50.00", "reason": "More."}
    )

    assert response.status_code == 422
    assert "Ask another admin." in response.text
    from krater.services import budget as budget_service

    assert budget_service.ceiling_cents(db_session, project) == 10_000


# --------------------------------------------------------------------------------------------------
# Launch instructions only while the launch gate would allow a launch
# --------------------------------------------------------------------------------------------------


def test_compute_off_notice_only_shows_while_a_project_could_launch(
    client: TestClient, login_as, approved_project, db_session: Session, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    project.status = ProjectStatus.WITHDRAWN
    db_session.flush()
    login_as(MEMBER_SUB)

    assert "Launching machines from Krater" not in client.get(f"/projects/{project.id}").text


def test_compute_on_vast_shows_the_budget_banner_without_a_workspace(
    client: TestClient, login_as, approved_project, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    login_as(MEMBER_SUB)

    with patch("krater.web.routers.projects.current_budget_flag", return_value="teardown"):
        assert "machines have been torn down" in client.get(f"/projects/{project.id}").text
    with patch("krater.web.routers.projects.current_budget_flag", return_value="final_warning"):
        assert "save your work now" in client.get(f"/projects/{project.id}").text


# --------------------------------------------------------------------------------------------------
# Per-project hourly cap
# --------------------------------------------------------------------------------------------------


def test_an_admin_sets_a_projects_hourly_cap_from_its_page(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    db_session.flush()
    login_as(ADMIN_SUB)

    page = client.get(f"/projects/{project.id}")
    assert "Now $5.00/hour" in page.text
    assert "(the default)" in page.text

    response = client.post(
        f"/projects/{project.id}/admin-hourly-cap",
        data={"csrf_token": get_csrf_token(page.text), "amount": "12.50", "reason": "Needs H100s."},
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.max_hourly_cost_cents == 1_250
    page = client.get(f"/projects/{project.id}")
    assert "Now $12.50/hour" in page.text
    assert "this project&#39;s own cap" in page.text


def test_a_blank_hourly_cap_goes_back_to_the_default(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    project.max_hourly_cost_cents = 900
    db_session.flush()
    login_as(ADMIN_SUB)

    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
    response = client.post(
        f"/projects/{project.id}/admin-hourly-cap",
        data={"csrf_token": csrf, "amount": "", "reason": "Done with the big runs."},
        follow_redirects=False,
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.max_hourly_cost_cents is None


def test_the_hourly_cap_form_shows_errors_by_the_field(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    login_as(ADMIN_SUB)

    for amount, message in (("0", "above zero"), ("lots", "valid dollar amount")):
        csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)
        response = client.post(
            f"/projects/{project.id}/admin-hourly-cap", data={"csrf_token": csrf, "amount": amount, "reason": "x"}
        )
        assert response.status_code == 422
        assert message in response.text


def test_a_non_admin_cannot_set_the_hourly_cap(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    login_as(REVIEWER_SUB)

    page = client.get(f"/projects/{project.id}")
    assert "Set hourly cap" not in page.text
    response = client.post(
        f"/projects/{project.id}/admin-hourly-cap",
        data={"csrf_token": get_csrf_token(page.text), "amount": "50", "reason": "x"},
    )

    assert response.status_code == 403


def test_the_final_write_up_is_rendered_as_markdown(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    project_service.start_completion(db_session, actor_for(member), project=project)
    project_service.update_draft(
        db_session, actor_for(member), project=project, write_up="## What we built\n\n*It works.*\n\n<b>raw</b>"
    )
    login_as(MEMBER_SUB)

    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Final write-up (draft)" in response.text
    assert "<h4>What we built</h4>" in response.text
    assert "<em>It works.</em>" in response.text
    assert "&lt;b&gt;raw&lt;/b&gt;" in response.text


def test_the_final_write_up_form_says_markdown_works(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    project_service.start_completion(db_session, actor_for(member), project=project)
    login_as(MEMBER_SUB)

    response = client.get(f"/projects/{project.id}/edit")

    assert response.status_code == 200
    assert "Write it in Markdown" in response.text
    assert 'data-image-widget="inline"' in response.text
    assert 'data-image-widget="primary"' in response.text
    assert f'formaction="/projects/{project.id}/gallery-preview"' in response.text
    assert 'formtarget="_blank"' in response.text


def _completion_draft(db_session: Session, login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    project_service.start_completion(db_session, actor_for(member), project=project)
    return project


def test_the_completion_form_saves_other_links_and_refuses_a_bad_one(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)
    form = {**_preview_form(csrf), "links": "https://slides.example.org/talk"}

    saved = client.post(f"/projects/{project.id}/edit", data=form, follow_redirects=False)

    assert saved.status_code == 303
    db_session.refresh(project)
    assert project.current_revision.links == ["https://slides.example.org/talk"]
    refused = client.post(f"/projects/{project.id}/edit", data={**form, "links": "slides.pdf"})
    assert refused.status_code == 422
    assert "slides.pdf: not a full http:// or https:// URL." in refused.text


def test_a_completion_form_without_the_links_box_keeps_the_links(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    """A page loaded before the field existed posts no `links`: saving it must not clear them."""
    project = _completion_draft(db_session, login_as, approved_project)
    project_service.update_draft(
        db_session, actor_for(login_as(MEMBER_SUB)), project=project, links=["https://slides.example.org/talk"]
    )
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)

    saved = client.post(f"/projects/{project.id}/edit", data=_preview_form(csrf), follow_redirects=False)

    assert saved.status_code == 303
    db_session.refresh(project)
    assert project.current_revision.links == ["https://slides.example.org/talk"]


def test_only_the_team_saves_a_completions_links(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(OTHER_MEMBER_SUB)
    csrf = get_csrf_token(client.get("/").text)

    response = client.post(
        f"/projects/{project.id}/edit", data={**_preview_form(csrf), "links": "https://x.example.org/"}
    )

    assert response.status_code in (403, 404)
    db_session.refresh(project)
    assert project.current_revision.links == []


def _preview_form(csrf: str, **values: str) -> dict[str, str]:
    return {
        "csrf_token": csrf,
        "title": "Unsaved Title",
        "repo_url": "https://github.com/example/rover",
        "write_up": "# Done\n\n**Yes.** <script>x()</script>\n\n- [x] shipped",
        "demo_url": "https://example.com/demo",
        "tags": "rover, ganymede",
        **values,
    }


def test_the_gallery_preview_shows_the_card_and_the_page_from_unsaved_values(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)

    response = client.post(f"/projects/{project.id}/gallery-preview", data=_preview_form(csrf))

    assert response.status_code == 200
    assert "Preview, not published." in response.text
    assert "In the gallery list" in response.text and 'class="gallery-list__item"' in response.text
    assert "<h1>Unsaved Title</h1>" in response.text
    assert '<span class="tag">rover</span>' in response.text
    assert 'href="https://example.com/demo"' in response.text
    assert "<h3>Done</h3>" in response.text and "<strong>Yes.</strong>" in response.text
    assert 'class="task-list-item-checkbox"' in response.text
    assert "<script>x()" not in response.text
    # A preview saves nothing.
    db_session.refresh(project)
    assert project.title != "Unsaved Title"
    assert "Done" not in (project.current_revision.write_up or "")


def test_the_gallery_preview_without_a_form_shows_the_saved_draft(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    """Some embedded browsers open the button's new tab as a plain GET; that shows the draft as saved."""
    project = _completion_draft(db_session, login_as, approved_project)
    project_service.update_draft(db_session, actor_for(login_as(MEMBER_SUB)), project=project, write_up="**Saved.**")

    response = client.get(f"/projects/{project.id}/gallery-preview")

    assert response.status_code == 200
    assert "<strong>Saved.</strong>" in response.text
    assert "as the draft is saved now" in response.text


def test_the_gallery_preview_leaves_out_a_link_it_would_refuse(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)

    response = client.post(
        f"/projects/{project.id}/gallery-preview", data=_preview_form(csrf, demo_url="javascript:alert(1)")
    )

    assert response.status_code == 200
    assert "javascript:" not in response.text
    assert "View demo" not in response.text


def test_an_empty_write_up_previews_as_in_the_gallery(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)

    response = client.post(f"/projects/{project.id}/gallery-preview", data=_preview_form(csrf, write_up="  "))

    assert response.status_code == 200
    assert "No write-up." in response.text


def test_only_the_team_can_preview_the_gallery_page(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(REVIEWER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)

    response = client.post(f"/projects/{project.id}/gallery-preview", data=_preview_form(csrf))

    assert response.status_code == 403


def test_the_gallery_preview_needs_a_completion_draft(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}").text)

    response = client.post(f"/projects/{project.id}/gallery-preview", data=_preview_form(csrf), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{project.id}"


def test_the_gallery_preview_needs_the_csrf_token(
    client: TestClient, login_as, approved_project, db_session: Session
) -> None:
    project = _completion_draft(db_session, login_as, approved_project)
    login_as(MEMBER_SUB)

    response = client.post(f"/projects/{project.id}/gallery-preview", data={"title": "x"})

    assert response.status_code == 403


def test_a_project_withdrawn_as_a_draft_offers_no_editing(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    detail = client.get(f"/projects/{project.id}")
    assert "Withdraw this draft?" in detail.text and "running jobs stop" not in detail.text
    csrf = get_csrf_token(detail.text)
    client.post(f"/projects/{project.id}/withdraw", data={"csrf_token": csrf}, follow_redirects=False)
    db_session.refresh(project)
    assert project.status is ProjectStatus.WITHDRAWN

    page = client.get(f"/projects/{project.id}").text
    assert "Edit draft" not in page
    assert "Submit for review" not in page
    edit = client.get(f"/projects/{project.id}/edit", follow_redirects=False)
    assert edit.status_code == 303
    assert edit.headers["location"].endswith(f"/projects/{project.id}")
