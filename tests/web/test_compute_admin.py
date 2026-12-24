"""HTTP-level tests for the compute settings pages: /admin/compute and /admin/compute/projects/{id}."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import AuditEvent
from krater.services import compute_settings, provider_settings, queue_priority
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.test_compute_pages import _job

FORM = {
    "reliability_floor_bp": "0.95",
    "bid_margin_percent": "10",
    "pause_grace_minutes": "5",
    "move_after_minutes": "30",
    "box_idle_minutes": "30",
    "box_destroy_hours": "24",
    "reconcile_alert_percent": "10",
    "runner_start_minutes": "10",
    "heartbeat_timeout_minutes": "30",
    "runner_self_stop_minutes": "180",
    "box_sync_deadline_minutes": "10",
    "box_resume_timeout_minutes": "10",
    "storage_quota_gb": "50",
    "transfer_cap_microusd_per_gb": "20",
    "transfer_warn_percent": "10",
    "max_machines": "4",
    "job_idle_warn_minutes": "30",
}


def test_compute_settings_require_sign_in(client: TestClient) -> None:
    response = client.get("/admin/compute", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_non_admins_get_403(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    login_as(REVIEWER_SUB)

    assert client.get("/admin/compute").status_code == 403
    assert client.get(f"/admin/compute/projects/{project.id}").status_code == 403


def test_non_admins_cannot_post(client: TestClient, login_as, create_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    page = client.get(f"/projects/{project.id}")
    token = get_csrf_token(page.text)

    response = client.post(
        "/admin/compute", data={**FORM, "bid_margin_percent": "50", "reason": "r", "csrf_token": token}
    )
    assert response.status_code == 403
    response = client.post(
        f"/admin/compute/projects/{project.id}", data={"bid_margin_percent": "50", "reason": "r", "csrf_token": token}
    )
    assert response.status_code == 403
    assert compute_settings.global_policy(db_session).bid_margin_percent == 10


def test_admin_sees_and_saves_the_defaults(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute")
    assert page.status_code == 200
    assert 'value="0.95"' in page.text
    assert "Every project follows the defaults." in page.text

    response = client.post(
        "/admin/compute",
        data={
            **FORM,
            "reliability_floor_bp": "0.97",
            "reason": "Too many flaky hosts.",
            "csrf_token": get_csrf_token(page.text),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert compute_settings.global_policy(db_session).reliability_floor_bp == 9700
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == compute_settings.AUDIT_GLOBAL)).one()
    assert event.reason == "Too many flaky hosts."


def test_bad_values_redisplay_the_form(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute")

    response = client.post(
        "/admin/compute",
        data={**FORM, "box_idle_minutes": "two", "reason": "", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert "Enter a number for box idle." in response.text
    assert 'value="two"' in response.text
    assert compute_settings.global_policy(db_session).box_idle_minutes == 30


def test_admin_overrides_one_project(client: TestClient, login_as, create_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Override Me")
    login_as(ADMIN_SUB)

    detail = client.get(f"/projects/{project.id}")
    assert f"/admin/compute/projects/{project.id}" in detail.text
    page = client.get(f"/admin/compute/projects/{project.id}")
    assert page.status_code == 200
    assert "Default: 0.95" in page.text

    response = client.post(
        f"/admin/compute/projects/{project.id}",
        data={"bid_margin_percent": "20", "reason": "Needs to hold its bid.", "csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    policy = compute_settings.effective_policy(db_session, project)
    assert policy.bid_margin_percent == 20
    assert policy.overridden == {"bid_margin_percent"}
    overview = client.get("/admin/compute")
    assert "Override Me" in overview.text
    assert "Bid margin: 20 %" in overview.text


def test_project_override_errors_redisplay(client: TestClient, login_as, create_project) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    login_as(ADMIN_SUB)
    page = client.get(f"/admin/compute/projects/{project.id}")

    response = client.post(
        f"/admin/compute/projects/{project.id}",
        data={
            "move_after_minutes": "2",
            "pause_grace_minutes": "10",
            "reason": "r",
            "csrf_token": get_csrf_token(page.text),
        },
    )

    assert response.status_code == 422
    assert "at least the pause grace" in response.text


def test_unknown_project_is_a_404(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)

    assert client.get(f"/admin/compute/projects/{uuid.uuid4()}").status_code == 404


def test_admin_sees_spend_checks_that_did_not_match(client: TestClient, login_as, create_project, db_session) -> None:
    from datetime import UTC, datetime

    from krater.models import SpendReconciliation

    member = login_as(MEMBER_SUB)
    project = create_project(member, title="Mismatched")
    db_session.add(
        SpendReconciliation(
            project_id=project.id,
            checked_at=datetime(2026, 10, 11, 13, 7, tzinfo=UTC),
            instance_count=1,
            estimate_microusd=64_000,
            actual_microusd=100_000,
            alerted=True,
            details=[],
        )
    )
    db_session.flush()
    login_as(ADMIN_SUB)

    page = client.get("/admin/compute").text

    assert "Mismatched" in page
    assert "$0.0640" in page and "$0.1000" in page


def test_the_page_shows_vasts_search_quota(client: TestClient, login_as, db_session) -> None:
    from datetime import UTC, datetime, timedelta

    from krater.compute import search_quota
    from krater.vast import SearchQuota

    login_as(ADMIN_SUB)
    assert "searched Vast yet." in client.get("/admin/compute").text

    now = datetime.now(UTC)
    reset = now + timedelta(hours=3)
    search_quota.record(db_session, SearchQuota(limit=20_000, remaining=0, reset_at=reset), now=now)
    db_session.commit()

    page = client.get("/admin/compute").text
    assert "<strong>0 of 20,000</strong> search rows left" in page
    assert "no job or box can start until the reset" in page


def test_the_page_shows_the_workers_recent_problems(client: TestClient, login_as, db_session) -> None:
    from datetime import UTC, datetime

    from krater.services import ops_alerts

    login_as(ADMIN_SUB)
    assert "problems-title" not in client.get("/admin/compute").text

    ops_alerts.record_failure(db_session, "compute_schedule", "VastError: <401> bad key", now=datetime.now(UTC))
    db_session.commit()

    page = client.get("/admin/compute").text
    assert "The compute scheduler keeps failing" in page and "VastError: &lt;401&gt; bad key" in page
    assert "problem-history" not in page  # one failure: its message is the whole story

    ops_alerts.record_failure(db_session, "compute_schedule", "VastUnavailableError: DNS", now=datetime.now(UTC))
    db_session.commit()
    page = client.get("/admin/compute").text
    assert "2 in the last 24 hours" in page
    assert page.count("VastUnavailableError: DNS") == 2  # the latest message, and the history's first row
    assert "VastError: &lt;401&gt; bad key" in page


def test_only_admins_see_the_workers_problems(client: TestClient, login_as, db_session) -> None:
    from datetime import UTC, datetime

    from krater.services import ops_alerts

    ops_alerts.record_failure(db_session, "compute_schedule", "VastUnavailableError: DNS", now=datetime.now(UTC))
    db_session.commit()
    login_as(MEMBER_SUB)
    response = client.get("/admin/compute")

    assert response.status_code in (403, 404) and "VastUnavailableError" not in response.text


def test_an_admin_sets_a_projects_priority_and_one_jobs(
    client: TestClient, login_as, approved_project, db_session, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    job = _job(db_session, project, member)
    login_as(ADMIN_SUB)
    page = client.get(f"/admin/compute/projects/{project.id}").text
    token = get_csrf_token(page)
    assert 'id="priority"' in page

    where = f"/admin/compute/projects/{project.id}/priority"
    missing = client.post(where, data={"priority": "4", "reason": "", "csrf_token": token})
    assert missing.status_code == 422 and "A reason is required." in missing.text
    saved = client.post(where, data={"priority": "4", "reason": "Demo", "csrf_token": token}, follow_redirects=False)
    assert saved.status_code == 303 and queue_priority.of_job(db_session, job) == 4

    queue = client.get("/admin/compute/queue").text
    assert job.name in queue and "from its project" in queue
    where = f"/admin/compute/queue/{job.id}"
    client.post(where, data={"priority": "5", "reason": "", "csrf_token": token})
    assert queue_priority.of_job(db_session, job) == 4
    client.post(where, data={"priority": "5", "reason": "Urgent", "csrf_token": token})
    assert queue_priority.of_job(db_session, job) == 5
    assert "Highest, set by a Krater admin" in client.get(f"/projects/{project.id}/compute/{job.id}").text


def test_a_long_queue_looks_each_project_up_once(client: TestClient, login_as, approved_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    asked = []
    listen = (db_session.get_bind(), "before_cursor_execute", lambda *args: asked.append(args[2]))
    counts = []
    for more in (1, 5):
        for _ in range(more):
            _job(db_session, project, member)
        db_session.expire_all()
        asked.clear()
        sa.event.listen(*listen)
        try:
            assert client.get("/admin/compute/queue").status_code == 200
        finally:
            sa.event.remove(*listen)
        counts.append(sum("FROM project_compute_settings \nWHERE" in sql for sql in asked))
    assert counts[0] == counts[1]


def test_only_admins_see_the_queue_and_change_priorities(client: TestClient, login_as, approved_project, db_session):
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    job = _job(db_session, project, member)
    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        data = {"priority": "5", "reason": "Us first", "csrf_token": get_csrf_token(client.get("/").text)}
        assert client.get("/admin/compute/queue").status_code == 403
        assert client.post(f"/admin/compute/queue/{job.id}", data=data).status_code == 403
        assert client.post(f"/admin/compute/projects/{project.id}/priority", data=data).status_code == 403
    assert queue_priority.of_job(db_session, job) == queue_priority.NORMAL


def test_an_admin_sets_the_partner_price_and_the_longest_runtime(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    assert 'id="partner-machine-hour"' in page and 'id="vast-machine-hour"' not in page
    data = {"price_multiplier": "1", "transfer_cap": "", "reason": "New year", "csrf_token": get_csrf_token(page)}
    where = "/admin/compute/providers/partner"

    bad_values = [("machine_hour", "free"), ("machine_hour", "NaN"), ("max_runtime", "Infinity"), ("max_runtime", "0")]
    for field, bad in bad_values:
        refused = client.post(where, data={**data, field: bad})
        assert refused.status_code == 422, (field, bad)
    client.post(where, data={**data, "machine_hour": "0.2", "max_runtime": "14"})
    assert provider_settings.machine_rate(db_session, "partner") == 200_000
    assert provider_settings.max_runtime(db_session, "partner") == 14 * 24 * 60
    # A page from before a deploy doesn't send the new fields: they stay.
    client.post(where, data={**data, "transfer_cap": "5"})
    assert provider_settings.machine_rate(db_session, "partner") == 200_000
    client.post(where, data={**data, "machine_hour": "", "max_runtime": ""})
    assert provider_settings.machine_rate(db_session, "partner") == 150_000
    assert provider_settings.max_runtime(db_session, "partner") == 30 * 24 * 60
