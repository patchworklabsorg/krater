"""The web side of granting less (or more) than a proposal asks for: the "Amount to grant" field on the approve
forms."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.models import AuditEvent, ProjectStatus
from krater.services import budget, projects
from krater.services.actor import GROUP_MEMBER, Actor
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token


def _post(client: TestClient, url: str, page_url: str, **data):
    csrf = get_csrf_token(client.get(page_url).text)
    return client.post(url, data={"csrf_token": csrf, **data}, follow_redirects=False)


def test_a_reviewer_grants_less_on_the_web(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert "Amount to grant (USD)" in page
    assert 'value="180.00"' in page  # starts at the full request

    response = _post(
        client,
        f"/projects/{project.id}/review",
        f"/projects/{project.id}",
        decision="approve",
        budget="50",
        reason="A smaller first step.",
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED
    assert budget.ceiling_cents(db_session, project) == 5_000
    page = client.get(f"/projects/{project.id}").text
    assert "Approved for $50.00 of the $180.00 asked for." in page  # the flash
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert "Approved for $50.00" in page
    assert "A smaller first step." in page


def test_the_full_amount_needs_no_reason(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    login_as(REVIEWER_SUB)

    response = _post(
        client, f"/projects/{project.id}/review", f"/projects/{project.id}", decision="approve", budget="180.00"
    )

    assert response.status_code == 303
    assert budget.ceiling_cents(db_session, project) == 18_000


def test_less_without_a_reason_is_refused_and_keeps_the_amount(
    client: TestClient, login_as, submitted_project, db_session
):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    db_session.commit()  # the refused review rolls back to here
    login_as(REVIEWER_SUB)

    response = _post(
        client, f"/projects/{project.id}/review", f"/projects/{project.id}", decision="approve", budget="50"
    )

    assert response.status_code == 422
    assert "Say why you&#39;re granting less" in response.text
    assert 'value="50"' in response.text
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_a_bad_amount_is_refused(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    db_session.commit()
    login_as(REVIEWER_SUB)

    response = _post(
        client, f"/projects/{project.id}/review", f"/projects/{project.id}", decision="approve", budget="lots"
    )

    assert response.status_code == 422
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_an_admin_grants_less_with_the_override(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    login_as(ADMIN_SUB)

    response = _post(
        client,
        f"/projects/{project.id}/admin-decide",
        f"/projects/{project.id}",
        decision="approve",
        reason="Board: $50 to start.",
        budget="50.00",
    )

    assert response.status_code == 303
    assert budget.ceiling_cents(db_session, project) == 5_000


def test_admin_reject_ignores_the_amount(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    login_as(ADMIN_SUB)

    response = _post(
        client,
        f"/projects/{project.id}/admin-decide",
        f"/projects/{project.id}",
        decision="reject",
        reason="Not this round.",
        budget="180.00",
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.CHANGES_REQUESTED


def test_the_team_reads_first_why_its_application_came_back(
    client: TestClient, login_as, submitted_project, db_session
):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    assert "Changes requested." not in client.get(f"/projects/{project.id}").text
    login_as(ADMIN_SUB)
    page = f"/projects/{project.id}"
    _post(client, f"{page}/admin-decide", page, decision="reject", reason="Say <b>which</b> dataset.", budget="180.00")

    seen = client.get(page).text
    assert "Changes requested." not in seen  # the notice is the team's
    assert seen.count("Say &lt;b&gt;which&lt;/b&gt; dataset.") == 1
    assert seen.count("No reviews yet") == 1  # the new draft, not the one that was decided
    login_as(MEMBER_SUB)
    seen = client.get(page).text
    assert "Changes requested." in seen and seen.count("Say &lt;b&gt;which&lt;/b&gt; dataset.") == 2
    assert "Who you are and your experience" in seen
    assert "Say &lt;b&gt;which&lt;/b&gt; dataset." in client.get(f"{page}/edit").text

    projects.submit(db_session, Actor(member, frozenset({GROUP_MEMBER})), project=project, criteria_read=True)
    db_session.commit()
    assert "Changes requested." not in client.get(page).text


def test_a_rejected_amendments_notice_ends_by_itself(client: TestClient, login_as, submitted_project, db_session):
    """The project goes on as it was, so nothing the team does would end it."""
    member = Actor(login_as(MEMBER_SUB), frozenset({GROUP_MEMBER}))
    project = submitted_project(member.user, budget_requested_cents=18_000)
    login_as(ADMIN_SUB)
    page = f"/projects/{project.id}"
    _post(client, f"{page}/admin-decide", page, decision="approve", reason="Go.", budget="180.00")
    db_session.refresh(project)
    projects.start_amendment(db_session, member, project=project)
    projects.submit(db_session, member, project=project, criteria_read=True)
    db_session.commit()
    _post(client, f"{page}/admin-decide", page, decision="reject", reason="Not this round.", budget="180.00")

    login_as(MEMBER_SUB)
    assert "Your amendment wasn't approved." in client.get(page).text
    db_session.execute(
        sa.update(AuditEvent)
        .where(AuditEvent.action == "admin_reject")
        .values(created_at=datetime.now(UTC) - timedelta(days=15))
    )
    db_session.commit()
    db_session.expire_all()
    seen = client.get(page).text
    assert "Your amendment wasn't approved." not in seen and "Not this round." in seen  # still in the history


def test_a_reviewer_grants_more_on_the_web(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert "or raise it to fund more" in page

    response = _post(
        client,
        f"/projects/{project.id}/review",
        f"/projects/{project.id}",
        decision="approve",
        budget="250",
        reason="It needs a bigger card.",
    )

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED
    assert budget.ceiling_cents(db_session, project) == 25_000
    page = client.get(f"/projects/{project.id}").text
    assert "Approved for $250.00, more than the $180.00 asked for." in page  # the flash
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert "Approved for $250.00" in page
    assert "It needs a bigger card." in page


def test_more_without_a_reason_is_refused_on_the_web(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    db_session.commit()  # the refused review rolls back to here
    login_as(REVIEWER_SUB)

    response = _post(
        client, f"/projects/{project.id}/review", f"/projects/{project.id}", decision="approve", budget="250"
    )

    assert response.status_code == 422
    assert "Say why you&#39;re granting more" in response.text
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_a_member_cant_grant_more(client: TestClient, login_as, submitted_project, db_session):
    # The team's own lead, a plain member who can see the project page but isn't a reviewer.
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    db_session.commit()

    response = _post(
        client,
        f"/projects/{project.id}/review",
        f"/projects/{project.id}",
        decision="approve",
        budget="250",
        reason="More, please.",
    )

    assert response.status_code == 403
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW
    assert budget.ceiling_cents(db_session, project) == 0


def test_an_admin_grants_more_with_the_override(client: TestClient, login_as, submitted_project, db_session):
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, budget_requested_cents=18_000)
    login_as(ADMIN_SUB)

    response = _post(
        client,
        f"/projects/{project.id}/admin-decide",
        f"/projects/{project.id}",
        decision="approve",
        reason="Board: fund the bigger card.",
        budget="250.00",
    )

    assert response.status_code == 303
    assert budget.ceiling_cents(db_session, project) == 25_000
