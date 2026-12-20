"""The web side of OSPool grants: recording one, its project page card, its valuation and the admin overview."""

from __future__ import annotations

from datetime import UTC, date, datetime

import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import AuditEvent, ComputeSettings, OspoolGrant
from krater.ospool.accounting import FakeAccounting
from krater.services import budget, compute_settings, grants, ospool_grants, projects
from krater.services.actor import Actor
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_application_form import _seed_price

NAME = "PatchworkLabs_Ganymede01"


def _post(client: TestClient, url: str, page_url: str, **data):
    csrf = get_csrf_token(client.get(page_url).text)
    return client.post(url, data={"csrf_token": csrf, **data}, follow_redirects=False)


def _held(client, login_as, submitted_project, db_session, weave_stub):
    """A project approved as awaiting a 3rd party review, its team all verified US residents."""
    _seed_price(db_session, name="A100", median_cents=150)
    member = login_as(MEMBER_SUB)
    project = submitted_project(member)
    login_as(REVIEWER_SUB)
    _post(
        client,
        f"/projects/{project.id}/review",
        f"/projects/{project.id}",
        decision="approve",
        funding_hold="awaiting_third_party_review",
    )
    weave_stub.set_us_resident(MEMBER_SUB, True)
    db_session.refresh(project)
    return project


def _record(client, project, **fields):
    data = {
        "ospool_project_name": NAME,
        "counted_from": "2026-11-01",
        "gpu_name": "A100",
        "rate": "",
        "rate_note": "",
        "reason": "OSPool approved it.",
    }
    data.update(fields)
    return _post(client, f"/projects/{project.id}/admin-ospool-grant", f"/projects/{project.id}", **data)


def test_an_admin_records_a_grant_and_the_page_reports_it(
    client: TestClient, login_as, submitted_project, db_session: Session, weave_stub
):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    login_as(ADMIN_SUB)
    assert "Record an OSPool grant" in client.get(f"/projects/{project.id}").text

    response = _record(client, project, rate="2.49", rate_note="A neocloud's posted price")

    assert response.status_code == 303
    grant = db_session.scalar(sa.select(OspoolGrant).where(OspoolGrant.project_id == project.id))
    assert grant.rate_override_microusd == 2_490_000
    assert grants.pending(db_session, project) is None
    assert budget.ceiling_cents(db_session, project) == 0
    client_accounting = FakeAccounting()
    client_accounting.set_day(NAME, date(2026, 11, 3), gpu_hours="4", core_hours="32", jobs=7)
    client_accounting.set_day(NAME, date(2026, 11, 4), core_hours="1000", jobs=40)
    compute_settings.org_limits(db_session)
    db_session.get(ComputeSettings, 1).cpu_core_hour_microusd = 6_000
    ospool_grants.import_usage(db_session, grant, client_accounting, now=datetime(2026, 11, 5, tzinfo=UTC))

    page = client.get(f"/projects/{project.id}").text
    assert "OSPool grant recorded." in page
    assert "Approved · OSPool" in page
    assert NAME in page
    assert "$9.96" in page  # 4 GPU-hours at $2.49
    assert "$15.96" in page  # and 1,000 CPU-only core-hours at $0.006
    assert "1,000.0 core-hours of jobs that used no GPU at Krater&#39;s CPU price, $0.006 per core-hour" in page
    assert "CPU-only jobs' core-hours at Krater&#39;s CPU price, $0.006 per core-hour" in page
    assert "OSPool valuation" in page
    assert "Record an OSPool grant" not in page
    admin_page = client.get("/admin").text
    assert "OSPool grants" in admin_page
    assert NAME in admin_page
    assert "Approved · OSPool" in admin_page

    # On a project with a grant its team and reviewers read the name too (docs/SPEC.md "OSPool grants").
    login_as(MEMBER_SUB)
    team_page = client.get(f"/projects/{project.id}").text
    assert "OSPool grant" in team_page and "Approved · OSPool" in team_page
    assert "Partner grant" not in team_page
    assert "$9.96" in team_page
    assert "OSG&#39;s public accounting" in team_page
    home = client.get("/").text
    assert "Approved · OSPool" in home
    login_as(REVIEWER_SUB)
    reviewer_page = client.get(f"/projects/{project.id}").text
    assert "OSPool grant" in reviewer_page and "Approved · OSPool" in reviewer_page
    assert "so this project can be sent to the OSPool" in reviewer_page


def test_a_reviewer_cant_record_one(client, login_as, submitted_project, db_session, weave_stub):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    login_as(REVIEWER_SUB)

    response = _record(client, project)

    assert response.status_code == 403
    assert db_session.scalar(sa.select(OspoolGrant)) is None


def test_bad_input_shows_on_the_form(client, login_as, submitted_project, db_session, weave_stub):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    db_session.commit()  # the refused post rolls back to here
    login_as(ADMIN_SUB)

    response = _record(client, project, ospool_project_name="not a name", rate="abc", counted_from="", reason="")

    # Every problem at once: the form's own (price, day) and the service's (name, reason).
    assert response.status_code == 422
    assert "Enter a price like 0.25 or 0.0587." in response.text
    assert "as OSG registered it" in response.text
    assert "Enter the day usage counts from." in response.text
    assert "A reason is required." in response.text
    assert db_session.scalar(sa.select(OspoolGrant)) is None


def test_a_team_not_all_us_residents_is_refused(client, login_as, submitted_project, db_session, weave_stub):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    weave_stub.set_us_resident(MEMBER_SUB, False)
    db_session.commit()
    login_as(ADMIN_SUB)

    response = _record(client, project)

    assert response.status_code == 303
    assert db_session.scalar(sa.select(OspoolGrant)) is None
    assert grants.pending(db_session, project) is not None


def test_an_admin_changes_the_valuation(client, login_as, submitted_project, db_session, weave_stub):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    login_as(ADMIN_SUB)
    _record(client, project)

    response = _post(
        client,
        f"/projects/{project.id}/admin-ospool-valuation",
        f"/projects/{project.id}",
        gpu_name="A100",
        rate="1.99",
        rate_note="Another neocloud",
        reason="Cheaper price found.",
    )

    assert response.status_code == 303
    grant = db_session.scalar(sa.select(OspoolGrant))
    assert grant.rate_override_microusd == 1_990_000
    assert "Valuation saved." in client.get(f"/projects/{project.id}").text
    event = db_session.scalar(sa.select(AuditEvent).where(AuditEvent.action == ospool_grants.AUDIT_VALUATION))
    assert event.reason == "Cheaper price found."


def test_a_member_cant_change_the_valuation(client, login_as, submitted_project, db_session, weave_stub):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    login_as(ADMIN_SUB)
    _record(client, project)
    login_as(MEMBER_SUB)

    response = _post(
        client,
        f"/projects/{project.id}/admin-ospool-valuation",
        f"/projects/{project.id}",
        gpu_name="A100",
        rate="0.01",
        rate_note="Mine",
        reason="Cheaper.",
    )

    assert response.status_code == 403
    assert db_session.scalar(sa.select(OspoolGrant)).rate_override_microusd is None


def test_the_pdf_leaves_ospool_usage_out_of_a_project_without_a_grant() -> None:
    import uuid

    from krater.models import ProjectStatus
    from krater.services.funder_packet import Packet, PacketRow
    from krater.web.funder_export import row_fields

    def row(usage: str) -> PacketRow:
        return PacketRow(
            project_id=uuid.uuid4(),
            title="Rover",
            summary="A rover.",
            compute_use="",
            training_data="",
            status=ProjectStatus.APPROVED,
            gpu=None,
            team_names=[],
            unnamed=0,
            team_size=1,
            all_us_residents=True,
            ospool_usage=usage,
        )

    packet = Packet(
        funder="ospool", generated_at=datetime(2026, 11, 7, tzinfo=UTC), rows=[], fields=("summary", "ospool_usage")
    )

    assert row_fields(packet, row("")) == [("Summary", "A rover.")]
    assert row_fields(packet, row("X1: 1.0 GPU-hours.")) == [
        ("Summary", "A rover."),
        ("OSPool usage", "X1: 1.0 GPU-hours."),
    ]


def test_the_projects_slack_channel_names_its_grant(
    client: TestClient, login_as, submitted_project, db_session: Session, weave_stub, monkeypatch
):
    # Only the team and reviewers read the channel, and the project now has a grant.
    posts: list[dict] = []
    monkeypatch.setattr(
        "krater.web.routers.projects.slack_post_admin_override.defer", lambda **kwargs: posts.append(kwargs)
    )
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    login_as(ADMIN_SUB)
    assert _record(client, project).status_code == 303
    response = _post(
        client,
        f"/projects/{project.id}/admin-ospool-valuation",
        f"/projects/{project.id}",
        gpu_name="A100",
        rate="1.99",
        rate_note="Another neocloud",
        reason="Cheaper price found.",
    )
    assert response.status_code == 303

    assert [post["action"] for post in posts] == [ospool_grants.AUDIT_RECORD, ospool_grants.AUDIT_VALUATION]
    assert posts[0]["extra"].startswith(f"OSPool project {NAME}, usage from 2026-11-01")
    assert db_session.scalar(sa.select(AuditEvent).where(AuditEvent.action == ospool_grants.AUDIT_RECORD)) is not None


def test_a_partner_funded_projects_pages_offer_no_krater_budget(
    client: TestClient, login_as, submitted_project, db_session: Session, weave_stub
):
    project = _held(client, login_as, submitted_project, db_session, weave_stub)
    login_as(ADMIN_SUB)
    assert _record(client, project, gpu_name="CPU only").status_code == 303  # no GPU price needed for CPU only

    member = Actor(user=login_as(MEMBER_SUB), groups=frozenset({"ganymede:member"}))
    page = client.get(f"/projects/{project.id}").text
    assert "Krater adds no budget to this\n      project" in page
    assert "Request a top-up" not in page and "ask for a top-up" not in page
    assert _post(client, f"/projects/{project.id}/amend", f"/projects/{project.id}").status_code == 303
    projects.update_draft(db_session, member, project=project, budget_requested_cents=50_000, criteria_read=True)
    projects.submit(db_session, member, project=project, criteria_read=True)
    db_session.commit()

    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert "approving moves the application on, and adds no Krater" in page
    assert "Fund it now?" not in page
    assert "a partner grant funds it: Krater adds no budget" in page
    response = _post(client, f"/projects/{project.id}/review", f"/projects/{project.id}", decision="approve")
    assert response.status_code == 303
    assert budget.ceiling_cents(db_session, project) == 0
    assert grants.pending(db_session, project) is None


def test_without_a_grant_only_an_admin_reads_the_name(client: TestClient, login_as, submitted_project, weave_stub):
    weave_stub.set_us_resident(MEMBER_SUB, True)
    project = submitted_project(login_as(MEMBER_SUB), title="Rover")

    assert "OSPool" not in client.get(f"/projects/{project.id}").text
    login_as(REVIEWER_SUB)
    reviewer_page = client.get(f"/projects/{project.id}").text
    assert "US residents" in reviewer_page and "OSPool" not in reviewer_page
    login_as(ADMIN_SUB)
    assert "so this project can be sent to the OSPool" in client.get(f"/projects/{project.id}").text


def test_names_ospool_is_the_team_reviewers_and_admins(db_session: Session, submitted_project, login_as):
    project = submitted_project(login_as(MEMBER_SUB))
    for sub in (MEMBER_SUB, REVIEWER_SUB, ADMIN_SUB):
        assert ospool_grants.names_ospool(actor_for(login_as(sub)), project), sub
    assert not ospool_grants.names_ospool(actor_for(login_as(OTHER_MEMBER_SUB)), project)
    assert ospool_grants.names_ospool(None, project)
    # No grant, so nothing names it.
    assert not ospool_grants.named_for(db_session, project, actor_for(login_as(MEMBER_SUB)))
