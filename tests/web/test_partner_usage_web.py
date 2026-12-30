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
from tests.test_signing_keys import KEY, KEY_ID
from tests.partner.support import always_open, poll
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


def test_use_by_month_is_split_by_site_code(db_session, used) -> None:
    december, november = partner_usage.by_month(db_session)

    assert december.month.isoformat() == "2026-12-01" and november.month.isoformat() == "2026-11-01"
    assert str(december.total.gpu_hours) == "4.0" and december.total.notional_cents == 60
    assert list(december.by_site) == ["PTN-4821"]
    assert list(november.by_site) == ["PTN-0093"] and november.total.notional_cents == 45


def test_a_long_rental_is_shared_out_over_the_months_it_ran_in(db_session, login_as, project) -> None:
    job = _job(db_session, project, login_as(MEMBER_SUB))
    began = datetime(2026, 11, 30, 23, tzinfo=UTC)
    _rental(db_session, job, machine="PTN-4821/m-1", at=began, hours=31 * 24 + 3, microusd=1_000_001)

    january, december, november = partner_usage.by_month(db_session)

    assert [str(p.total.gpu_hours) for p in (november, december, january)] == ["1.0", "744.0", "2.0"]
    parts = [p.total.notional_microusd for p in (november, december, january)]
    assert sum(parts) == 1_000_001 and parts[1] > 990_000  # to the micro-dollar, by the time in each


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
            token_sha256="a" * 64,
            token_at=now,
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
        token_sha256="a" * 64,
        token_at=now,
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


def test_a_machine_says_if_it_gets_no_jobs_for_its_image_keys(
    client: TestClient, login_as, db_session, monkeypatch
) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    machine = PartnerMachine(site_code="PTN-4821", machine_key="m-1", gpu_name="RTX 3090", num_gpus=2, available=True,
                             first_seen_at=now, last_seen_at=now)  # fmt: skip
    db_session.add(machine)
    for signing, keys, says in (
        ([], [], ""),
        ([KEY], [], "No image key"),
        ([KEY], ["b" * 64], "No image key"),
        ([KEY], ["b" * 64, KEY_ID], ""),
        ([], [KEY_ID], "Wants signed images"),
    ):
        monkeypatch.setattr(get_settings(), "compute_image_signing_keys", signing)
        machine.image_keys = keys
        db_session.flush()
        page = client.get("/admin/compute/partner").text
        assert [each for each in ("No image key", "Wants signed images") if each in page] == [says] * bool(says)


def test_the_disk_that_a_new_job_can_have_is_shown(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    machine = PartnerMachine(
        site_code="PTN-4821",
        machine_key="m-1",
        gpu_name="RTX 3090",
        num_gpus=2,
        disk_free_gb=80,
        token_sha256="a" * 64,
        token_at=now,
        first_seen_at=now,
        last_seen_at=now,
    )
    db_session.add(machine)
    db_session.flush()
    page = client.get("/admin/compute/partner").text
    assert "<td>110 GB" in page and "on its 2 free GPUs; 80 GB on one" in page

    machine.disk_free_gb = 0
    db_session.flush()
    assert "its disk is full, or it takes no new jobs" in client.get("/admin/compute/partner").text

    machine.disk_free_gb, machine.available = 80, False
    db_session.flush()
    assert "80 GB on one" not in client.get("/admin/compute/partner").text


def test_a_refused_site_token_shows_once_the_approval_is_a_minute_old(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    machine = PartnerMachine(
        site_code="PTN-4821",
        machine_key="m-1",
        gpu_name="RTX 3090",
        num_gpus=2,
        token_sha256="a" * 64,
        token_at=now - timedelta(hours=1),
        first_seen_at=now,
        last_seen_at=now,
    )
    db_session.add(machine)
    badge = "Site's token refused</span>"
    for after, shown in ((timedelta(seconds=1), False), (timedelta(minutes=30), True)):
        machine.refused_at = machine.token_at + after
        db_session.flush()
        assert (badge in client.get("/admin/compute/partner").text) is shown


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
                site_token_ok=True,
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


def test_a_partners_totals_leave_out_machines_that_arent_approved(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    now = datetime.now(UTC)
    for key, gpus, token, seen in (("m-1", 2, "a" * 64, now), ("m-2", 8, None, now - timedelta(minutes=6))):
        db_session.add(
            PartnerMachine(
                site_code="PTN-4821",
                machine_key=key,
                gpu_name="RTX 3090",
                num_gpus=gpus,
                token_sha256=token,
                token_at=now if token else None,
                first_seen_at=now,
                last_seen_at=seen,
            )
        )
    db_session.flush()

    page = client.get("/admin/compute/partner").text

    assert "2 machines · 2 GPUs, 0 in use · 1 not approved</p>" in page
    assert "<code>m-2</code>" in page and "Not approved" in page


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


def test_the_report_says_what_the_hours_were_for(client: TestClient, login_as, db_session, used, monkeypatch) -> None:
    login_as(ADMIN_SUB)
    assert "staging has a report of its own" not in client.get("/admin/compute/partner").text
    poll(db_session, always_open(), datetime.now(UTC), loan="home")  # from now on a machine can be lent
    assert "staging has a report of its own" in client.get("/admin/compute/partner").text
    lines = client.get("/admin/compute/partner?format=csv").text.splitlines()
    assert lines[:2] == ["month,gpu_hours,notional_value_usd,use", "2026-12,4.0,0.60,projects"]

    db_session.execute(sa.update(PartnerMachine).values(loan=None))
    db_session.commit()
    monkeypatch.setattr(get_settings(), "compute_partner_use", "testing")
    report = client.get("/admin/compute/partner?format=csv")
    assert report.text.splitlines()[1] == "2026-12,4.0,0.60,testing"
    assert "partner-compute-testing.csv" in report.headers["content-disposition"]
    assert "own testing" in client.get("/admin/compute/partner").text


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


def test_the_page_says_what_a_machine_costs(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute/partner").text
    assert "$0.15" in page and "/admin/compute#provider-partner" in page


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


# -- Tokens --------------------------------------------------------------------------------------------------------


@pytest.fixture
def machine(db_session) -> PartnerMachine:
    now = datetime.now(UTC)
    row = PartnerMachine(
        site_code="PTN-4821", machine_key="m-1", gpu_name="RTX 3090", num_gpus=2, first_seen_at=now, last_seen_at=now
    )
    db_session.add(row)
    db_session.flush()
    return row


def _decide(client: TestClient, machine: PartnerMachine, decision: str, *, reason: str = "Compared.", **more):
    token = get_csrf_token(client.get("/admin/compute/partner").text)
    data = {"machine_id": str(machine.id), "decision": decision, "reason": reason, "csrf_token": token, **more}
    return client.post("/admin/compute/partner/machines", data=data)


def test_an_admin_approves_then_cancels_a_machines_token(client: TestClient, login_as, db_session, machine) -> None:
    login_as(ADMIN_SUB)
    machine.asked_sha256, machine.asked_at = "3f9a0c1d77e2b804" + "0" * 48, datetime.now(UTC)
    db_session.flush()
    page = client.get("/admin/compute/partner").text
    assert "asks to join" in page and "3f9a 0c1d 77e2 b804" in page and "Not approved" in page

    page = _decide(client, machine, "approve", asked=machine.asked_sha256).text

    assert "has its token" in page and "asks to join" not in page and "Its own" in page
    assert machine.token_sha256 is not None

    page = _decide(client, machine, "cancel").text

    assert "is cancelled" in page and "Not approved" in page and machine.token_sha256 is None


def test_a_machine_goes_off_the_list(client: TestClient, login_as, db_session, machine) -> None:
    login_as(ADMIN_SUB)

    page = _decide(client, machine, "remove").text

    assert "is off the list" in page and "No partner machine has polled" in page


def test_a_decision_that_cant_be_made_says_why(client: TestClient, login_as, db_session, machine) -> None:
    login_as(ADMIN_SUB)

    assert "A reason is required." in _decide(client, machine, "remove", reason=" ").text
    assert "has no token to cancel" in _decide(client, machine, "cancel").text
    assert "ask for a token" in _decide(client, machine, "approve", asked="").text
    assert "Choose what to do" in _decide(client, machine, "dance").text
    assert "Choose a machine." in _decide(client, machine, "cancel", machine_id="").text


def test_the_page_counts_the_machines_on_the_sites_token(client: TestClient, login_as, db_session, machine) -> None:
    login_as(ADMIN_SUB)
    assert "shared token" not in client.get("/admin/compute/partner").text
    machine.site_token_ok = True
    db_session.flush()

    assert "1 machine still uses the site's shared token" in client.get("/admin/compute/partner").text


def test_only_admins_decide_about_machines(client: TestClient, login_as, machine) -> None:
    login_as(REVIEWER_SUB)
    token = get_csrf_token(client.get("/").text)
    data = {"machine_id": str(machine.id), "decision": "remove", "reason": "r"}

    assert client.post("/admin/compute/partner/machines", data={**data, "csrf_token": token}).status_code == 403
    login_as(ADMIN_SUB)
    assert client.post("/admin/compute/partner/machines", data=data).status_code == 403


def _reporting(db_session, *, ago: int = 0, available: bool = True, **use) -> PartnerMachine:
    """A machine whose agent polled with its use `ago` minutes back."""
    reading = {
        "age_seconds": 1,
        "cpu_percent": 41.2,
        "mem_bytes": 2**30,
        "mem_total_bytes": 2**36,
        "disk_used_bytes": 2**35,
        "disk_total_bytes": 2**40,
        "net_in_bps": 80 * 2**20,
        "net_out_bps": 2**20,
        "net_speed_bps": 125_000_000,
        "gpus": [{"index": 0, "util": 97, "mem_bytes": 2**30, "temp_c": 66, "power_w": 310, "power_limit_w": 350}],
        "address": "10.77.1.9",
        **use,
    }
    at = datetime.now(UTC) - timedelta(minutes=ago)
    poll(db_session, always_open(), at, available=available, use=reading)
    return db_session.scalar(sa.select(PartnerMachine))


def test_a_machines_row_says_its_newest_use_and_links_to_its_page(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    machine = _reporting(db_session)

    page = client.get("/admin/compute/partner").text

    assert "CPU 41%, GPU 97%, network 80 MB/s in" in page
    assert f'href="/admin/compute/partner/machines/{machine.id}"' in page

    machine.use_at -= timedelta(minutes=6)
    db_session.flush()
    assert "CPU 41%" not in client.get("/admin/compute/partner").text


def test_a_machines_page_shows_its_figures_and_charts(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    for ago in (12, 6, 0):
        machine = _reporting(db_session, ago=ago)

    page = client.get(f"/admin/compute/partner/machines/{machine.id}")

    assert page.status_code == 200
    assert "41%" in page.text and "80.0 MB/s" in page.text and "10.77.1.9" not in page.text
    for caption in ("CPU", "Memory", "Disk", "Network in", "Network out", "GPU use", "GPU memory", "temperature",
                    "GPU power"):  # fmt: skip
        assert caption in page.text
    # Rows five minutes apart make lines, not dots.
    assert page.text.count("<polyline") == 9


def test_a_machine_that_the_partner_uses_shows_nothing_current(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    _reporting(db_session, ago=10)
    machine = _reporting(db_session, available=False)

    page = client.get(f"/admin/compute/partner/machines/{machine.id}").text

    assert "Partner using it" in page and "<dt>CPU</dt>" not in page
    assert "CPU 41%" not in client.get("/admin/compute/partner").text


def test_a_machine_whose_agent_is_too_old_says_so(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    poll(db_session, always_open(), datetime.now(UTC))
    machine = db_session.scalar(sa.select(PartnerMachine))

    page = client.get(f"/admin/compute/partner/machines/{machine.id}").text

    assert "No figures now" in page and "No readings in the last 24 hours" in page
    assert "CPU" not in client.get("/admin/compute/partner").text.split("<tbody>")[-1]


def test_an_unknown_machine_is_not_found(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)

    assert client.get(f"/admin/compute/partner/machines/{uuid.uuid4()}").status_code == 404


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_admins_see_a_machines_page(client: TestClient, login_as, db_session, sub) -> None:
    machine = _reporting(db_session)
    login_as(sub)

    assert client.get(f"/admin/compute/partner/machines/{machine.id}").status_code == 403
