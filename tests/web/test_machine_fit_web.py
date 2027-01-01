"""How many machines can run a job (`krater.services.machine_fit`): on the job form, in the API, on the page of a job
that waits for its model, and on an admin's copy."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import ComputeCluster, ComputeJob, PartnerMachine, StoredModel
from krater.services import machine_fit
from tests.conftest import ADMIN_SUB, MEMBER_SUB, get_csrf_token
from tests.partner.support import CODE, site_entry
from tests.web.conftest import _as
from tests.web.test_clusters_web import BODY, off, on  # noqa: F401
from tests.web.test_job_provider_web import PARTNER_FORM

FORM = {**PARTNER_FORM, "disk_gb": "64", "machines": "3"}
WARNING = "2 machines can take this job now, but it needs 3. 1 more has too little free disk for 64 GB."
ADVICE = "With 48 GB of disk, 3 could."

pytestmark = pytest.mark.usefixtures("site")


@pytest.fixture
def site(on, db_session, monkeypatch, tmp_path) -> None:  # noqa: F811
    """Two machines with room, and one with too little: 80 GB, less 30 for an image."""
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    windows = [{"days": days, "start": a, "end": b} for a, b in (("00:00", "12:00"), ("12:00", "00:00"))]
    path = tmp_path / "sites.json"
    path.write_text(json.dumps({"sites": [site_entry(windows=windows)]}))
    monkeypatch.setattr(get_settings(), "partner_sites_file", str(path))
    now = datetime.now(UTC)
    for key, free in (("m-1", 900), ("m-2", 900), ("m-small", 80)):
        disk = {"free_gb": free, "shared_gb": 0, "shared_left_gb": {}, "projects_here": [], "images_in_use": []}
        machine = PartnerMachine(site_code=CODE, machine_key=key, gpu_name="RTX 3090", num_gpus=2, gpu_ram_mb=24_576)
        machine.first_seen_at = machine.last_seen_at = now
        machine.token_sha256, machine.disk, machine.available = key.ljust(64, "0"), disk, True
        db_session.add(machine)
    db_session.flush()


def _send(client: TestClient, project, **fields):
    page = client.get(f"/projects/{project.id}/compute/new").text
    data = {**FORM, **fields, "csrf_token": get_csrf_token(page)}
    return client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)


def _count(db_session, what=ComputeCluster) -> int:
    return db_session.scalar(sa.select(sa.func.count()).select_from(what))


def test_the_form_says_it_and_asks_before_it_queues(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    estimate = _send(client, project, action="estimate")
    assert WARNING in estimate.text and ADVICE in estimate.text and 'name="confirm_fit"' not in estimate.text

    asked = _send(client, project)
    assert asked.status_code == 200 and WARNING in asked.text and 'name="confirm_fit"' in asked.text
    assert "data transfer cost" not in asked.text and _count(db_session) == 0
    for page in (estimate.text, asked.text):
        assert CODE not in page and "m-small" not in page

    assert _send(client, project, confirm_fit="on").status_code == 303
    assert _count(db_session) == 1


def test_a_job_that_can_start_is_queued_at_once(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    assert _send(client, project, machines="2").status_code == 303
    assert _send(client, project, disk_gb="48").status_code == 303  # what it suggested
    assert _count(db_session) == 2


def test_the_form_counts_a_sweep(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    page = _send(client, project, machines="1", copies="9", action="estimate").text
    # Two GPUs each, one job for each GPU; the project's own limit is lower or the same.
    said = re.search(r"Of the 9 jobs, (\d) can run at once now", page)
    assert said and 1 <= int(said[1]) <= 4


def test_an_admin_sees_which_machines(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    assert _send(client, project, confirm_fit="on").status_code == 303
    job = db_session.scalars(sa.select(ComputeJob)).first()
    login_as(ADMIN_SUB)
    url = f"/projects/{project.id}/compute/{job.id}/copy"
    page = client.get(url).text
    data = {"seen_state": "queued", "csrf_token": get_csrf_token(page), "machines": "3", "disk_gb": "65"}
    data |= {"max_runtime_minutes": "480", "command": "python work.py", "reason": "More disk"}
    asked = client.post(url, data=data)
    assert asked.status_code == 200 and "for 65 GB" in asked.text and f"{CODE}/m-small" in asked.text
    assert _count(db_session) == 1
    assert client.post(url, data={**data, "confirm_fit": "on"}, follow_redirects=False).status_code == 303
    assert _count(db_session) == 2


def test_the_api_queues_it_and_says_so(client: TestClient, project, db_session) -> None:
    where, body = f"/api/v1/projects/{project.id}/jobs", {**BODY, "disk_gb": 64}
    estimate = client.post(f"{where}/estimate", json=body, headers=_as(MEMBER_SUB)).json()["fit"]
    assert (estimate["ready"], estimate["disk"], estimate["possible"]) == (2, 1, 2)
    assert (estimate["can_start"], estimate["smaller_disk_gb"]) == (False, 48)
    assert estimate["text"].startswith(WARNING) and "jobs_at_once" not in estimate

    queued = client.post(where, json=body, headers=_as(MEMBER_SUB))
    assert queued.status_code == 201 and queued.json()["fit"] == estimate  # a script never gets a question
    assert CODE not in queued.text and "m-small" not in queued.text

    single = {k: v for k, v in body.items() if k not in ("machines", "machine_commands")}
    sweep = client.post(f"{where}/estimate", json={**single, "jobs": 9}, headers=_as(MEMBER_SUB)).json()["fit"]
    assert sweep["can_start"] and sweep["jobs_at_once"] >= 1
    wrong = client.post(f"{where}/estimate", json={**single, "jobs": "9"}, headers=_as(MEMBER_SUB))
    assert wrong.status_code == 422


def test_nothing_is_said_or_asked_where_krater_doesnt_know_its_machines(
    client: TestClient, login_as, project, monkeypatch, tmp_path
) -> None:
    (tmp_path / "broken.json").write_text("{")
    login_as(MEMBER_SUB)
    for path in ("", str(tmp_path / "none.json"), str(tmp_path / "broken.json")):
        monkeypatch.setattr(get_settings(), "partner_sites_file", path)
        assert "machine-fit" not in _send(client, project, action="estimate").text
        assert _send(client, project).status_code == 303


def test_a_job_that_waits_for_its_model_says_it_at_once(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    url = _send(client, project, confirm_fit="on").headers["location"]
    assert "machine-fit" not in client.get(url).text  # its reason to wait says it, once there is no model to wait for
    model = StoredModel(source="hub", name="acme/tiny", files=[], total_bytes=1, state="pending")
    model.created_at = model.used_at = datetime.now(UTC)
    db_session.add(model)
    db_session.flush()
    jobs = list(db_session.scalars(sa.select(ComputeJob)))
    for job in jobs:
        job.model, job.model_name = model, "acme/tiny"
    db_session.flush()

    page = client.get(url).text
    assert WARNING in page and "m-small" not in page
    shown = client.get(f"/api/v1/jobs/{jobs[0].id}", headers=_as(MEMBER_SUB)).json()
    assert shown["fit"]["text"].startswith(WARNING)
    login_as(ADMIN_SUB)
    page = client.get(url).text
    assert f"{CODE}/m-small" in page and 'id="without-disk"' not in page  # not twice


def test_the_query_is_the_schedulers(db_session, project, client, login_as, monkeypatch) -> None:
    """Field by field, but for the price, which doesn't keep a machine out."""
    from dataclasses import replace

    from krater.compute import cluster_schedule, scheduler
    from krater.partner.client import PartnerClient

    login_as(MEMBER_SUB)
    assert _send(client, project, confirm_fit="on").status_code == 303
    jobs = list(db_session.scalars(sa.select(ComputeJob).order_by(ComputeJob.cluster_number)))
    asked = []
    monkeypatch.setattr(PartnerClient, "cluster_machines", lambda self, query: asked.append(query) or [])
    ours = machine_fit._query(db_session, project, jobs[0], None)
    real = scheduler.Scheduler.__new__(scheduler.Scheduler)
    real.session, real.settings = db_session, get_settings()
    real._policy = lambda project: machine_fit.compute_settings.effective_policy(db_session, project)
    real.provider_settings = machine_fit.provider_settings.get(db_session, "partner")
    theirs = cluster_schedule._query(real, jobs, rental_type="bid", price_microusd=1)
    assert replace(theirs, max_price_microusd=None) == ours


def test_a_smaller_disk_holds_the_image(db_session, project, client, login_as) -> None:
    login_as(MEMBER_SUB)
    assert _send(client, project, confirm_fit="on").status_code == 303
    job = db_session.scalars(sa.select(ComputeJob)).first()
    sizes = {"files_bytes": 0, "now": datetime.now(UTC)}
    for gigabytes, best in ((45, 48), (49, 49), (51, None)):  # the small machine has 50
        fit = machine_fit._check(db_session, project, job, image=None, image_bytes=gigabytes * 10**9, **sizes)
        assert fit.smaller_disk_gb == best


def test_a_sweep_of_jobs_on_several_machines_runs_one_at_a_time(db_session, project, client, login_as) -> None:
    login_as(MEMBER_SUB)
    left = lambda: machine_fit._places_left(db_session, project, "partner", cluster=True)  # noqa: E731
    assert left() == 1
    assert _send(client, project, machines="2").status_code == 303
    assert left() == 1  # it only waits
    db_session.scalars(sa.select(ComputeCluster)).one().state = "running"
    db_session.flush()
    assert left() == 0


def test_an_offline_machine_is_counted_apart(client: TestClient, login_as, project, db_session) -> None:
    db_session.execute(sa.update(PartnerMachine).values(last_seen_at=datetime.now(UTC) - timedelta(minutes=10)))
    login_as(MEMBER_SUB)
    page = _send(client, project, machines="1").text
    assert "3 are offline. As it is, no machine can run it." in page
