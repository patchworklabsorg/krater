"""Who sees a partner site's `PTN-` code on a job: admins, on the job's page and on /admin/live. Everybody else sees
only "Partner compute" (docs/compute/partner.md "Sites and their codes")."""

from __future__ import annotations

import dataclasses
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.compute import scheduler
from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeOutbid,
    ProjectStatus,
)
from krater.services import compute_jobs, partner_usage, provider_settings
from krater.services.compute_jobs import JobSpec
from krater.weave import StubWeaveClient
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB
from tests.partner.support import Clock, make_client, make_sites, poll, price
from tests.web.conftest import actor_for

CODE = "PTN-1234"
#: Inside the test site's window (every day, 06:00 to 14:00 UTC).
NOW = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
SPEC = JobSpec(
    name="train",
    image="ghcr.io/alice/train:v3",
    command="python train.py",
    gpu_names=("RTX 3090",),
    target_microusd=200_000,
    max_microusd=300_000,
    on_outbid=ComputeOutbid.MOVE,
    provider="partner",
)


@pytest.fixture
def job(monkeypatch, db_session, login_as, approved_project, weave_stub) -> ComputeJob:
    """A job that the real scheduler has just put on machine `m-1` of site PTN-1234."""
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    # The shipped provider runs SIFs. These tests swap that off so the fixture can queue a job that names a Docker
    # image; the assert fails loudly if the shipped flag ever changes, instead of leaving the tests green on a path
    # Krater no longer has.
    assert providers.registered()["partner"].runs_sif
    providers.register(dataclasses.replace(providers.registered()["partner"], runs_sif=False))  # no SIF to build
    settings = get_settings()
    monkeypatch.setattr(settings, "compute_mode", "off")
    monkeypatch.setattr(settings, "compute_providers", ["partner"])
    monkeypatch.setattr(settings, "weave_cli_client_id", "krater-cli-app")
    member, reviewer, admin = login_as(MEMBER_SUB), login_as(REVIEWER_SUB), login_as(ADMIN_SUB)
    project = approved_project(member, reviewer)
    provider_settings.set_allowed(db_session, actor_for(admin), project, ["partner"], reason="Pilot project.")
    price(db_session, NOW - timedelta(hours=1))
    sites = make_sites(code=CODE)
    poll(db_session, sites, NOW)
    queued = compute_jobs.submit_job(
        db_session, actor_for(member), project=project, spec=SPEC, cap_cents=500, now=NOW, weave_client=weave_stub
    )
    scheduler.run_all(
        db_session,
        settings,
        now=NOW,
        runner_sha256="ab" * 32,
        weave_client=weave_stub,
        clients={"partner": make_client(db_session, sites, Clock(NOW))},
    )
    [row] = queued.instances
    assert row.provider_machine_id == f"{CODE}/m-1"
    return queued


def _page(job: ComputeJob) -> str:
    return f"/projects/{job.project_id}/compute/{job.id}"


def test_an_admin_sees_the_site_code_on_the_job_and_beside_its_events(client: TestClient, login_as, job) -> None:
    login_as(ADMIN_SUB)

    page = client.get(_page(job)).text

    assert re.search(rf"<dt>Partner site</dt>\s*<dd>\s*<code>{CODE}</code>", page)
    assert re.search(rf"<td>Renting 1 × RTX 3090 at [^<]*<span class=\"muted nowrap\">\({CODE}\)</span></td>", page)
    assert "<td>Queued.</td>" in page  # no machine yet, so no site
    assert "m-1" not in page  # the code says which site; the machine's key is not for this page


def test_the_job_page_keeps_every_site_of_a_job_that_moved(client: TestClient, login_as, db_session, job) -> None:
    first = job.instances[0]
    first.state = ComputeInstanceState.DESTROYED
    for attempt, machine in ((2, "PTN-1234/m-2"), (3, "PTN-5678/m-9")):
        db_session.add(
            ComputeInstance(
                job_id=job.id,
                attempt=attempt,
                provider="partner",
                label=f"krater-moved-{attempt}",
                state=ComputeInstanceState.DESTROYED,
                provider_offer_id="m",
                provider_machine_id=machine,
                gpu_name="RTX 3090",
                interruptible=True,
                gpu_microusd=150_000,
                disk_microusd=0,
            )
        )
    job.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    db_session.refresh(job)
    login_as(ADMIN_SUB)

    page = client.get(_page(job)).text

    assert re.search(r"<code>PTN-1234</code>, <code>PTN-5678</code>\s*<div", page)


def test_an_admin_sees_the_site_code_on_the_live_page(client: TestClient, login_as, job) -> None:
    login_as(ADMIN_SUB)

    page = client.get("/admin/live").text

    assert f'1× RTX 3090<div class="muted nowrap">Partner compute, {CODE}</div>' in page
    assert "m-1" not in page


def test_a_machine_of_another_provider_has_no_site(client: TestClient, login_as, db_session, job) -> None:
    job.instances[0].provider = "vast"
    db_session.flush()
    login_as(ADMIN_SUB)

    assert "Partner site" not in client.get(_page(job)).text
    assert "Partner compute," not in client.get("/admin/live").text


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_the_team_and_reviewers_never_see_the_code(client: TestClient, login_as, job, sub) -> None:
    login_as(sub)
    project = f"/projects/{job.project_id}"

    for path in (_page(job), project, f"{project}/compute", "/", "/gallery"):
        page = client.get(path)
        assert page.status_code == 200, path
        assert "PTN-" not in page.text and "Partner site" not in page.text, path
    assert "Renting 1 × RTX 3090" in client.get(_page(job)).text  # the event is there, without its site
    live = client.get("/admin/live")
    assert live.status_code == 403 and "PTN-" not in live.text


def test_a_member_of_another_project_sees_nothing_of_the_job(client: TestClient, login_as, job) -> None:
    login_as(OTHER_MEMBER_SUB)

    for path in (_page(job), f"/projects/{job.project_id}/compute", "/admin/live"):
        page = client.get(path)
        assert page.status_code in (403, 404) and "PTN-" not in page.text, path


def test_the_public_gallery_never_has_the_code(client: TestClient, db_session, job) -> None:
    job.project.status = ProjectStatus.COMPLETED
    db_session.flush()
    client.cookies.clear()

    for path in ("/gallery", f"/gallery/{job.project_id}"):
        page = client.get(path)
        assert page.status_code == 200 and "PTN-" not in page.text, path


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB, ADMIN_SUB])
def test_the_api_that_the_cli_reads_never_has_the_code(client: TestClient, job, sub) -> None:
    """Also not for an admin: a terminal's output is easy to paste into a project's channel."""
    headers = {"Authorization": f"Bearer {StubWeaveClient.cli_token_for(sub)}"}

    detail = client.get(f"/api/v1/jobs/{job.id}", headers=headers)
    listed = client.get(f"/api/v1/projects/{job.project_id}/jobs", headers=headers)

    assert detail.status_code == 200 and listed.status_code == 200
    assert any(event["kind"] == "renting" for event in detail.json()["events"])
    assert "PTN-" not in detail.text and "PTN-" not in listed.text


def test_what_krater_writes_about_the_job_never_has_the_code(db_session, job) -> None:
    """The team gets the job's reason and its events' text as they are, on the page and from the API."""
    events = db_session.scalars(sa.select(ComputeEvent).where(ComputeEvent.job_id == job.id)).all()

    assert {"queued", "renting"} <= {event.kind for event in events}
    assert not [event for event in events if "PTN-" in f"{event.message} {event.payload}"]
    assert "PTN-" not in job.state_reason


def test_a_refused_rental_never_names_the_machine(client: TestClient, login_as, db_session, job, weave_stub) -> None:
    """The partner takes the machine back between Krater's search and its rental: the refusal is in the job's events."""
    sites, later = make_sites(code=CODE), NOW + timedelta(minutes=1)
    member = login_as(MEMBER_SUB)
    second = compute_jobs.submit_job(
        db_session,
        actor_for(member),
        project=job.project,
        spec=dataclasses.replace(SPEC, name="second"),
        cap_cents=500,
        now=NOW,
        weave_client=weave_stub,
    )
    partner = make_client(db_session, sites, Clock(later))
    create = partner.create_instance

    def taken_back(offer_id, request):
        poll(db_session, sites, later, available=False)
        return create(offer_id, request)

    partner.create_instance = taken_back
    poll(db_session, sites, later)
    scheduler.run_all(
        db_session,
        get_settings(),
        now=later,
        runner_sha256="ab" * 32,
        weave_client=weave_stub,
        clients={"partner": partner},
    )

    page = client.get(_page(second)).text
    headers = {"Authorization": f"Bearer {StubWeaveClient.cli_token_for(MEMBER_SUB)}"}
    answer = client.get(f"/api/v1/jobs/{second.id}", headers=headers).text
    for text in (page, answer):
        assert "refused the rental: partner compute: the machine has no 1 free GPUs now" in text
        assert "PTN-" not in text and "m-1" not in text


def test_a_partner_instance_with_no_machine_id_is_no_site() -> None:
    """A partner row whose machine id is still NULL must give no site, not the site "unknown"."""
    with_id, without_id = uuid.uuid4(), uuid.uuid4()
    job = SimpleNamespace(
        instances=[
            SimpleNamespace(id=with_id, provider="partner", provider_machine_id=f"{CODE}/m-1"),
            SimpleNamespace(id=without_id, provider="partner", provider_machine_id=None),
            SimpleNamespace(id=uuid.uuid4(), provider="vast", provider_machine_id="12345"),
        ]
    )
    assert partner_usage.codes_for_job(job) == {with_id: CODE}
