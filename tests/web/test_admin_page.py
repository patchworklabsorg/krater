"""HTTP-level tests for the admin overview page, /admin."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.models import (
    ApprovalPolicy,
    ApprovalStage,
    BudgetEntry,
    BudgetEntryKind,
    QuiltOutbox,
    QuiltOutboxState,
    SpendSnapshot,
    SpendSource,
)
from krater.services import guardian
from krater.services import projects as project_service
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token


def test_admin_page_requires_sign_in(client: TestClient) -> None:
    response = client.get("/admin", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_non_admin_gets_403(client: TestClient, login_as) -> None:
    login_as(REVIEWER_SUB)

    response = client.get("/admin")

    assert response.status_code == 403


def test_admin_sees_projects_grouped_by_status_and_the_default_policy_note(
    client: TestClient, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    submitted_project(member, title="Pending One")

    login_as(ADMIN_SUB)
    response = client.get("/admin")

    assert response.status_code == 200
    assert "Pending One" in response.text
    assert "Every stage uses the default" in response.text


def test_admin_page_lists_configured_policies(client: TestClient, login_as, db_session) -> None:
    db_session.add(ApprovalPolicy(stage=ApprovalStage.PROPOSAL, min_approvals=2))
    db_session.flush()

    login_as(ADMIN_SUB)
    response = client.get("/admin")

    assert response.status_code == 200
    assert "Every stage uses the default" not in response.text
    assert "Proposal" in response.text


def test_more_projects_need_no_more_queries(client: TestClient, login_as, db_session, submitted_project) -> None:
    said: list[str] = []
    listen = (db_session.connection(), "before_cursor_execute", lambda *args: said.append(args[2]))

    def _queries() -> int:
        login_as(ADMIN_SUB)
        db_session.expire_all()
        said.clear()
        sa.event.listen(*listen)
        response = client.get("/admin")
        sa.event.remove(*listen)
        assert response.status_code == 200 and "Project 0" in response.text
        return len(said)

    member = login_as(MEMBER_SUB)
    projects = [submitted_project(member, title=f"Project {n}") for n in range(2)]
    few = _queries()
    member = login_as(MEMBER_SUB)
    projects += [submitted_project(member, title=f"Project {n}") for n in range(2, 9)]
    assert _queries() == few

    kind, source = BudgetEntryKind.INITIAL_APPROVAL, next(iter(SpendSource))
    for cents in (12_300, 700):
        db_session.add(BudgetEntry(project_id=projects[3].id, amount_cents=cents, kind=kind, actor_id=member.id))
    for minute, cents in enumerate((100, 900, 400)):
        taken = datetime(2026, 12, 24, 12, minute, tzinfo=UTC)
        db_session.add(
            SpendSnapshot(project_id=projects[3].id, estimated_spend_cents=cents, taken_at=taken, source=source)
        )
    db_session.flush()
    for one, many in zip(projects, project_service.project_summaries(db_session, projects), strict=True):
        alone = project_service.project_summary(db_session, project=one)
        assert dataclasses.replace(alone, policy_explanation=None) == many
    assert (many.ceiling_cents, many.spend_cents) == (0, 0)
    assert project_service.project_summaries(db_session, projects[3:4])[0].remaining_cents == 13_000 - 400


# --------------------------------------------------------------------------------------------------
# Delivery to Quilt
# --------------------------------------------------------------------------------------------------


def _failed_quilt_row(db_session, project) -> QuiltOutbox:
    row = db_session.scalars(sa.select(QuiltOutbox).where(QuiltOutbox.external_id == str(project.id))).one()
    row.state = QuiltOutboxState.FAILED
    row.last_status = 409
    row.last_error = "submission_exists"
    db_session.flush()
    return row


def test_admin_page_lists_events_quilt_refused(client: TestClient, login_as, submitted_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member, title="Refused One"))

    login_as(ADMIN_SUB)
    response = client.get("/admin")

    assert response.status_code == 200
    assert "Delivery to Quilt" in response.text
    assert "Refused by Quilt" in response.text
    assert str(row.id) in response.text
    assert "submission_exists" in response.text


def test_a_submission_quilt_never_took_has_no_dismiss_button(
    client: TestClient, login_as, submitted_project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member))
    row.last_status, row.last_error = 422, "invalid_event"
    db_session.flush()

    login_as(ADMIN_SUB)
    page = client.get("/admin").text

    assert f'/admin/quilt/{row.id}/retry"' in page
    assert f'/admin/quilt/{row.id}/dismiss"' not in page
    assert "it can&#39;t be" in page or "it can't be" in page

    csrf = get_csrf_token(page)
    response = client.post(f"/admin/quilt/{row.id}/dismiss", data={"csrf_token": csrf, "reason": "Not needed."})
    assert "Fix what Quilt refused, then retry it." in response.text
    db_session.refresh(row)
    assert row.state is QuiltOutboxState.FAILED


def test_the_quilt_section_is_shown_once_and_not_in_the_title(
    client: TestClient, login_as, submitted_project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    _failed_quilt_row(db_session, submitted_project(member))

    login_as(ADMIN_SUB)
    response = client.get("/admin")

    title = response.text.split("<title>", 1)[1].split("</title>", 1)[0]
    assert "Quilt" not in title
    assert response.text.count('id="quilt"') == 1


def test_admin_can_retry_a_refused_event(client: TestClient, login_as, submitted_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get("/admin").text)

    response = client.post(
        f"/admin/quilt/{row.id}/retry", data={"csrf_token": csrf, "reason": "Fixed."}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/admin#quilt"
    db_session.refresh(row)
    assert row.state is QuiltOutboxState.PENDING


def test_admin_can_dismiss_a_refused_event(client: TestClient, login_as, submitted_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get("/admin").text)

    response = client.post(
        f"/admin/quilt/{row.id}/dismiss", data={"csrf_token": csrf, "reason": "Not needed."}, follow_redirects=False
    )

    assert response.status_code == 303
    db_session.refresh(row)
    assert row.state is QuiltOutboxState.SKIPPED


def test_a_quilt_action_without_a_reason_changes_nothing(
    client: TestClient, login_as, submitted_project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member))
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get("/admin").text)

    response = client.post(f"/admin/quilt/{row.id}/retry", data={"csrf_token": csrf, "reason": ""})

    assert response.status_code == 200  # back on /admin, with the error flashed
    assert "A reason is required" in response.text
    db_session.refresh(row)
    assert row.state is QuiltOutboxState.FAILED


def test_a_non_admin_cannot_retry_or_dismiss(client: TestClient, login_as, submitted_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member))
    login_as(REVIEWER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)

    for action in ("retry", "dismiss"):
        response = client.post(f"/admin/quilt/{row.id}/{action}", data={"csrf_token": csrf, "reason": "x"})
        assert response.status_code == 403
    db_session.refresh(row)
    assert row.state is QuiltOutboxState.FAILED


def test_quilt_actions_need_a_csrf_token(client: TestClient, login_as, submitted_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    row = _failed_quilt_row(db_session, submitted_project(member))
    login_as(ADMIN_SUB)

    response = client.post(f"/admin/quilt/{row.id}/retry", data={"reason": "x"})

    assert response.status_code == 403


# --------------------------------------------------------------------------------------------------
# Public gallery
# --------------------------------------------------------------------------------------------------


def test_admin_chooses_how_the_gallery_names_minors(client: TestClient, login_as, db_session) -> None:
    from krater.models import AuditEvent, GalleryMinorNames
    from krater.services import site_settings

    login_as(ADMIN_SUB)
    page = client.get("/admin").text
    assert 'value="first" checked' in page  # the default

    response = client.post(
        "/admin/gallery",
        data={"csrf_token": get_csrf_token(page), "gallery_minor_names": "hidden", "reason": "Parents asked."},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert site_settings.current(db_session).gallery_minor_names is GalleryMinorNames.HIDDEN
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == site_settings.AUDIT_UPDATE)).one()
    assert event.reason == "Parents asked."
    assert event.payload["changed"]["gallery_minor_names"] == {"old": "first", "new": "hidden"}


def test_the_gallery_setting_needs_a_reason_and_an_admin(client: TestClient, login_as, db_session) -> None:
    from krater.models import GalleryMinorNames
    from krater.services import site_settings

    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get("/admin").text)
    client.post("/admin/gallery", data={"csrf_token": csrf, "gallery_minor_names": "full", "reason": " "})
    assert site_settings.current(db_session).gallery_minor_names is GalleryMinorNames.FIRST

    login_as(REVIEWER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    response = client.post("/admin/gallery", data={"csrf_token": csrf, "gallery_minor_names": "full", "reason": "x"})
    assert response.status_code == 403
    assert site_settings.current(db_session).gallery_minor_names is GalleryMinorNames.FIRST


# --------------------------------------------------------------------------------------------------
# Budget held for verification
# --------------------------------------------------------------------------------------------------


def test_admin_sees_held_budget_and_who_it_waits_on(
    client: TestClient, login_as, approved_project, weave_stub, monkeypatch
) -> None:
    # Fixture users from krater/weave/stub_users.json: a minor whose ID verification is still in review.
    minor = login_as("PWLMINORONE")
    reviewer = login_as(REVIEWER_SUB)
    approved_project(minor, reviewer, title="Held Rover", budget_requested_cents=12_500)

    login_as(ADMIN_SUB)
    page = client.get("/admin").text

    assert "Budget held" in page
    assert "Held Rover" in page and "$125.00" in page and "Approval" in page
    assert f"Milo Minor (PWLMINORONE): ID verification in Weave is still in review; {guardian.MINOR_NOTE}" in page

    weave_stub.set_verification_status("PWLMINORONE", "verified")
    assert "Everyone is verified. It's added within five minutes." in client.get("/admin").text


def test_the_held_list_is_empty_without_holds(client: TestClient, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    approved_project(member, reviewer, title="Funded Rover")

    login_as(ADMIN_SUB)
    page = client.get("/admin").text

    assert "No budget is held." in page
