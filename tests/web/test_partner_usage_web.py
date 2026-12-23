"""Partner compute's use: the service (`krater.services.partner_usage`), the project page's "Partner compute" figure,
and the admin page `/admin/compute/partner` with its grant report."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import AuditEvent, ComputeInstance, ComputeInstanceState, PartnerMachine
from krater.services import partner_usage
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.partner.support import price
from tests.web.conftest import actor_for
from tests.web.test_compute_pages import _job


@pytest.fixture(autouse=True)
def compute_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    return approved_project(member, reviewer)


def _rental(db_session, job, *, machine: str, at: datetime, hours: float, microusd: int, n: int = 1) -> None:
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=n,
            provider="partner",
            label=f"krater-job-partner-{job.id.hex[:8]}-{n}",
            provider_instance_id=str(uuid.uuid4()),
            provider_machine_id=machine,
            state=ComputeInstanceState.DESTROYED,
            provider_offer_id="m",
            gpu_name="RTX 3090",
            interruptible=True,
            gpu_microusd=150_000,
            disk_microusd=0,
            run_seconds=int(hours * 3600),
            accrued_microusd=microusd,
            created_at=at,
        )
    )
    db_session.flush()


@pytest.fixture
def used(db_session, login_as, project):
    """Three rentals: two at PTN-4821 in December (one with 2 GPUs), one at PTN-0093 in November."""
    member = login_as(MEMBER_SUB)
    one = _job(db_session, project, member)
    two = _job(db_session, project, member, name="eval", num_gpus=2)
    _rental(db_session, one, machine="PTN-4821/m-1", at=datetime(2026, 12, 3, tzinfo=UTC), hours=2, microusd=300_000)
    _rental(db_session, two, machine="PTN-4821/m-2", at=datetime(2026, 12, 9, tzinfo=UTC), hours=1, microusd=300_000)
    _rental(
        db_session, one, machine="PTN-0093/m-a", at=datetime(2026, 11, 20, tzinfo=UTC), hours=3, microusd=450_000, n=2
    )
    return project


def test_a_projects_use_is_gpu_hours_and_notional_value(db_session, used) -> None:
    usage = partner_usage.for_project(db_session, used)

    # 2 h + 1 h on 2 GPUs + 3 h: 7 GPU-hours, worth $1.05.
    assert str(usage.gpu_hours) == "7.0" and usage.notional_cents == 105


def test_use_by_month_is_split_by_site_code(db_session, used) -> None:
    december, november = partner_usage.by_month(db_session)

    assert december.month.isoformat() == "2026-12-01" and november.month.isoformat() == "2026-11-01"
    assert str(december.total.gpu_hours) == "4.0" and december.total.notional_cents == 60
    assert list(december.by_site) == ["PTN-4821"]
    assert list(november.by_site) == ["PTN-0093"] and november.total.notional_cents == 45


def test_the_project_page_shows_partner_compute_without_a_site_code(client: TestClient, login_as, used) -> None:
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{used.id}").text

    assert "Partner compute" in page and "7.0 GPU-hours" in page and "worth $1.05" in page
    assert "PTN-" not in page


def test_a_project_that_never_used_it_shows_nothing(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    assert "Partner compute" not in client.get(f"/projects/{project.id}").text


def test_admins_see_use_by_site_and_machines(client: TestClient, login_as, db_session, used) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    db_session.add(
        PartnerMachine(
            site_code="PTN-4821",
            machine_key="m-1",
            gpu_name="RTX 3090",
            num_gpus=2,
            gpu_ram_mb=24_576,
            available=True,
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    db_session.flush()

    page = client.get("/admin/compute/partner")

    assert page.status_code == 200
    assert "December 2026" in page.text and "PTN-4821" in page.text and "PTN-0093" in page.text
    assert "<code>m-1</code>" in page.text and "2 &times; RTX 3090" in page.text


def test_a_machine_that_stopped_polling_isnt_shown_as_free(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    machine = PartnerMachine(
        site_code="PTN-4821",
        machine_key="m-1",
        gpu_name="RTX 3090",
        num_gpus=2,
        gpu_ram_mb=24_576,
        available=True,
        first_seen_at=now,
        last_seen_at=now,
    )
    db_session.add(machine)
    db_session.flush()
    page = client.get("/admin/compute/partner").text
    assert "<td>Yes</td>" in page and "Not polling" not in page

    for minutes in (3, 6):  # it gets no new jobs after 2, and loses the ones it has after 5
        machine.last_seen_at = now - timedelta(minutes=minutes)
        db_session.flush()
        page = client.get("/admin/compute/partner").text
        assert "Not polling" in page and "<td>Yes</td>" not in page


def test_machines_are_grouped_by_the_partner_they_belong_to(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    for code, key, gpus, seen in (
        ("PTN-4821", "m-1", 2, now),
        ("PTN-0093", "m-1", 1, now),
        ("PTN-4821", "m-2", 2, now - timedelta(minutes=6)),
    ):
        db_session.add(
            PartnerMachine(
                site_code=code,
                machine_key=key,
                gpu_name="RTX 3090",
                num_gpus=gpus,
                first_seen_at=now,
                last_seen_at=seen,
            )
        )
    db_session.flush()

    small, large = partner_usage.sites(db_session, now=now)

    assert (small.code, small.gpus, small.not_polling) == ("PTN-0093", 1, 0)
    assert (large.code, large.gpus, large.gpus_in_use, large.not_polling) == ("PTN-4821", 4, 0, 1)
    assert [line.machine.machine_key for line in large.machines] == ["m-1", "m-2"]
    page = client.get("/admin/compute/partner").text
    assert page.count("Partner <code>PTN-") == 2
    assert "1 machine · 1 GPU, 0 in use</p>" in page
    assert "2 machines · 4 GPUs, 0 in use · 1 not polling</p>" in page


def test_the_grant_report_has_monthly_totals_and_no_site_codes(client: TestClient, login_as, used) -> None:
    login_as(ADMIN_SUB)

    report = client.get("/admin/compute/partner?format=csv")

    assert report.status_code == 200 and report.headers["content-type"].startswith("text/csv")
    assert report.text.splitlines() == [
        "month,gpu_hours,notional_value_usd",
        "2026-12,4.0,0.60",
        "2026-11,3.0,0.45",
    ]
    assert "PTN-" not in report.text


def test_the_report_by_site_splits_each_month_by_code(client: TestClient, login_as, db_session, project, used) -> None:
    job = _job(db_session, project, login_as(MEMBER_SUB), name="third")
    _rental(db_session, job, machine="PTN-7007/m-1", at=datetime(2026, 12, 31, tzinfo=UTC), hours=5, microusd=70_000)
    login_as(ADMIN_SUB)

    report = client.get("/admin/compute/partner?format=csv&by=site")

    assert report.text.splitlines() == [
        "month,site,gpu_hours,notional_value_usd",
        "2026-12,PTN-4821,4.0,0.60",
        "2026-12,PTN-7007,5.0,0.07",
        "2026-11,PTN-0093,3.0,0.45",
    ]


def test_a_machine_whose_gpu_has_no_price_says_so(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    price(db_session, now - timedelta(hours=1), "RTX 4090")
    for code, gpu in (("PTN-4821", "RTX 4090"), ("PTN-0093", "Rare GPU 9000")):
        db_session.add(
            PartnerMachine(
                site_code=code, machine_key="m-1", gpu_name=gpu, num_gpus=1, first_seen_at=now, last_seen_at=now
            )
        )
    db_session.flush()

    lines = {line.machine.site_code: line.rate_microusd for line in partner_usage.machines(db_session, now=now)}

    assert lines["PTN-0093"] is None and lines["PTN-4821"] > 0
    assert client.get("/admin/compute/partner").text.count("No price") == 1


def test_only_admins_see_the_partner_page(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    assert client.get("/admin/compute/partner").status_code == 403
    assert client.get("/admin/compute/partner?format=csv").status_code == 403


def _machine(db_session, code: str = "PTN-4821") -> None:
    now = datetime.now(UTC)
    db_session.add(
        PartnerMachine(
            site_code=code, machine_key="m-1", gpu_name="RTX 3090", num_gpus=2, first_seen_at=now, last_seen_at=now
        )
    )
    db_session.flush()


def test_an_admin_names_a_partner_on_its_page_only(client: TestClient, login_as, db_session, used) -> None:
    _machine(db_session)
    login_as(ADMIN_SUB)
    url = "/admin/compute/partner"
    token = get_csrf_token(client.get(url).text)

    def save(name: str) -> str:
        return client.post(f"{url}/PTN-4821/name", data={"name": name, "csrf_token": token}).text

    page = save("  Example   <Lab> ")
    assert "Example &lt;Lab&gt; <code>PTN-4821</code></h3>" in page
    assert '<td class="break">Example &lt;Lab&gt; <code>PTN-4821</code></td>' in page
    save("Example <Lab>")  # no change, no entry

    for other in (f"{url}?format=csv&by=site", "/admin/activity", f"/projects/{used.id}"):
        response = client.get(other)
        assert response.status_code == 200 and "Example" not in response.text

    assert "at most 80 characters" in save("x" * 81)
    assert "Partner <code>PTN-4821</code></h3>" in save(" ")
    entries = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == partner_usage.AUDIT_NAMED)).all()
    assert sorted(entry.payload["named"] for entry in entries) == [False, True]
    assert all(entry.payload["site"] == "PTN-4821" for entry in entries)


def test_only_a_partner_with_machines_can_be_named_and_only_by_an_admin(
    client: TestClient, login_as, db_session
) -> None:
    _machine(db_session)
    login_as(ADMIN_SUB)
    token = get_csrf_token(client.get("/admin/compute/partner").text)
    data = {"name": "Example", "csrf_token": token}
    assert client.post("/admin/compute/partner/PTN-0001/name", data=data).status_code == 404

    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        data["csrf_token"] = get_csrf_token(client.get("/account/ssh-keys").text)
        assert client.post("/admin/compute/partner/PTN-4821/name", data=data).status_code == 403
    assert partner_usage.names(db_session) == {}


def test_two_admins_who_name_a_partner_at_once_both_succeed(db_session, login_as, monkeypatch) -> None:
    _machine(db_session)
    admin = actor_for(login_as(ADMIN_SUB))
    monkeypatch.setattr(partner_usage, "names", lambda session: {})  # neither sees the other's name yet
    partner_usage.set_name(db_session, admin, "PTN-4821", "First")
    partner_usage.set_name(db_session, admin, "PTN-4821", "Second")
    monkeypatch.undo()
    assert partner_usage.names(db_session) == {"PTN-4821": "Second"}


def test_a_name_that_cant_be_saved_isnt_logged(client: TestClient, login_as, db_session, monkeypatch, caplog) -> None:
    _machine(db_session)
    login_as(ADMIN_SUB)
    token = get_csrf_token(client.get("/admin/compute/partner").text)
    db_session.commit()  # the failed save rolls back
    # Alembic's `fileConfig` (run when the test database is migrated) disables loggers that already exist.
    for name in ("krater.services.partner_usage", "krater.web.app"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)

    page = client.post(  # Postgres takes no NUL in a text
        "/admin/compute/partner/PTN-4821/name", data={"name": "Example\x00Lab", "csrf_token": token}
    )

    assert "save the name. Try again." in page.text
    assert "couldn't save the name of PTN-4821" in caplog.text
    assert "Example" not in caplog.text and "Example" not in page.text
