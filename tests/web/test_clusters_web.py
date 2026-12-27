"""One job on several machines (docs/compute/clusters.md): the job form, the API, the pages that list jobs, the admin's
settings and queue."""

from __future__ import annotations

import dataclasses
import re
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeCluster,
    ComputeClusterLink,
    ComputeClusterState,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    PartnerMachine,
)
from krater.services import provider_settings, queue_priority
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_api import _as
from tests.web.test_job_provider_web import PARTNER_FORM, _shapes

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
BODY = {
    "name": "train",
    "image": "ghcr.io/alice/train:v3",
    "command": "python work.py",
    "gpu_names": ["RTX 3090"],
    "machines": 3,
    "machine_commands": {"1": "bash main.sh"},
    "max_spend_cents": 5000,
}


@pytest.fixture
def project(login_as, approved_project):
    return approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))


@pytest.fixture
def off(monkeypatch, login_as, project, db_session) -> None:
    """Partner compute alone, as an admin first turns it on: every job runs on one machine."""
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "partner"])
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")
    info = providers.registered()["partner"]
    monkeypatch.setitem(providers._REGISTRY, "partner", dataclasses.replace(info, runs_sif=False))
    provider_settings.set_allowed(db_session, actor_for(login_as(ADMIN_SUB)), project, ["partner"], reason="Pilot")


@pytest.fixture
def on(off, login_as, db_session) -> None:
    provider_settings.update(
        db_session,
        actor_for(login_as(ADMIN_SUB)),
        "partner",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        reason="Cluster pilot",
        max_cluster_machines=16,
    )


def _clusters(db_session) -> list[ComputeCluster]:
    return list(db_session.scalars(sa.select(ComputeCluster)))


def _submit(client: TestClient, project, **changes) -> dict:
    answer = client.post(f"/api/v1/projects/{project.id}/jobs", json={**BODY, **changes}, headers=_as(MEMBER_SUB))
    assert answer.status_code == 201, answer.text
    return answer.json()


@pytest.fixture
def cluster(client, project, on, db_session) -> ComputeCluster:
    _submit(client, project)
    return _clusters(db_session)[0]


def test_the_form_asks_for_machines_only_where_a_job_can_have_several(client, login_as, project, off) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert 'name="machines"' not in page and "cluster" not in _shapes(page)["partner"]["has"]


def test_the_page_says_what_a_lost_machine_would_cost(client, login_as, project, cluster, monkeypatch):
    login_as(MEMBER_SUB)
    for protection, says in [
        ({"step": None, "newest": 300}, "Not protected yet."),
        ({"step": 200, "newest": 300}, "it goes on from step 200. The newest, step 300, isn&#39;t copied yet"),
        ({"step": 300, "newest": 300}, "it goes on from step 300.</p>"),
        ({"step": None, "newest": None}, None),
        (None, None),
    ]:
        monkeypatch.setattr("krater.compute.clusters.protection", lambda session, cluster, answer=protection: answer)
        page = client.get(f"/projects/{project.id}/compute/{cluster.members[0].id}").text.replace("isn't", "isn&#39;t")
        assert says in page if says else "If a machine is lost" not in page and "Not protected" not in page, protection


def test_a_cluster_from_the_form(client: TestClient, login_as, project, db_session, on) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "1 to 16." in page and "cluster" in _shapes(page)["partner"]["has"]
    data = {**PARTNER_FORM, "machines": "12", "command_machine": ["1", ""], "machine_command": ["bash main.sh", ""]}
    data["csrf_token"] = get_csrf_token(page)

    estimate = client.post(f"/projects/{project.id}/compute", data={**data, "action": "estimate"}).text
    assert "Up to $14.40 if it runs its full 8 hours, at $0.15 an hour for each of its 12 machines" in estimate
    assert "bash main.sh</textarea>" in estimate and estimate.count('name="command_machine"') == 2

    response = client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)
    assert response.status_code == 303
    [cluster] = _clusters(db_session)
    commands = [job.command for job in cluster.members]
    assert commands == ["bash main.sh"] + ["python train.py"] * 11

    shown = client.get(response.headers["location"]).text
    assert "Its 12 machines" in shown and "$1.80" in shown and "<h1>train " in shown
    again = client.get(f"/projects/{project.id}/compute/new?from={cluster.members[3].id}").text
    assert 'name="machines" value="12"' in again and "bash main.sh</textarea>" in again
    assert 'value="train"' in again and "python train.py</textarea>" in again


def test_the_form_says_what_is_wrong_and_keeps_what_was_typed(
    client: TestClient, login_as, project, db_session, on
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    for fields, says in [
        ({"machines": "17"}, "Choose 1 to 16 machines."),
        ({"machines": "many"}, "Enter a whole number for machines."),
        ({"machines": "3", "command_machine": "4", "machine_command": "x"}, "there is no 4"),
        ({"machines": "3", "command_machine": "", "machine_command": "x"}, "Enter a whole number for machine."),
        ({"machines": "3", "command_machine": ["1", "1"], "machine_command": ["x", "y"]}, "two commands"),
    ]:
        data = {**PARTNER_FORM, **fields, "csrf_token": get_csrf_token(page)}
        refused = client.post(f"/projects/{project.id}/compute", data=data)
        assert refused.status_code == 422 and says in refused.text, fields
        assert f'name="machines" value="{fields["machines"]}"' in refused.text, fields
        assert _clusters(db_session) == [], fields


def test_the_api_answers_for_the_whole_cluster(client: TestClient, project, db_session, on) -> None:
    job = _submit(client, project)
    assert (job["name"], job["machines"], job["state"], job["max_spend_cents"]) == ("train", 3, "queued", 5000)
    assert job["estimate"]["machines"] == 3 and "each of its 3 machines" in job["estimate"]["summary"]
    [cluster] = _clusters(db_session)
    first, second, third = cluster.members
    for number, row in enumerate(cluster.members, start=1):
        row.state, row.spend_cents = ComputeJobState.RUNNING, 10 * number
    cluster.state, cluster.state_reason = ComputeClusterState.RUNNING, "Running."
    db_session.flush()

    listed = client.get(f"/api/v1/projects/{project.id}/jobs", headers=_as(MEMBER_SUB)).json()["jobs"]
    assert [(each["id"], each["spend_cents"]) for each in listed] == [(str(first.id), 60)]
    shown = client.get(f"/api/v1/jobs/{second.id}", headers=_as(MEMBER_SUB)).json()
    assert shown["cluster"]["number"] == 2 and shown["name"] == "train"
    assert [row["id"] for row in shown["cluster"]["members"]] == [str(row.id) for row in cluster.members]
    spec = shown["spec"]
    assert (spec["machines"], spec["machine_commands"]) == (3, {"1": "bash main.sh"})
    assert (spec["name"], spec["command"], spec["max_spend_cents"]) == ("train", "python work.py", 5000)

    # Who waits for the end downloads the results next: it isn't over while a machine still stores them.
    cluster.state = ComputeClusterState.SUCCEEDED
    first.state = second.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    assert client.get(f"/api/v1/jobs/{first.id}", headers=_as(MEMBER_SUB)).json()["state"] == "running"
    third.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    assert client.get(f"/api/v1/jobs/{first.id}", headers=_as(MEMBER_SUB)).json()["state"] == "succeeded"


@pytest.mark.parametrize("commands", ["bash main.sh", {"one": "x"}, {"1": 5}])
def test_the_api_refuses_commands_it_cant_read(client: TestClient, project, on, commands) -> None:
    body = {**BODY, "machine_commands": commands}
    answer = client.post(f"/api/v1/projects/{project.id}/jobs", json=body, headers=_as(MEMBER_SUB))
    assert answer.status_code == 422 and "machine_commands" in answer.json()["fields"]


def test_the_api_says_how_many_machines_a_provider_allows(client: TestClient, project, on) -> None:
    answer = client.get(f"/api/v1/projects/{project.id}/providers", headers=_as(MEMBER_SUB)).json()
    assert [each["max_machines"] for each in answer["providers"]] == [16]


def test_lists_show_a_cluster_once(client: TestClient, login_as, project, cluster) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute").text
    assert page.count(f"/projects/{project.id}/compute/{cluster.members[0].id}") == 1
    assert "on 3 machines" in page and str(cluster.members[1].id) not in page

    login_as(ADMIN_SUB)
    for path in ("/admin/live", "/admin/compute/queue"):
        page = client.get(path).text
        assert page.count(f"/compute/{cluster.members[0].id}") == 1, path
        assert "3 machines" in page and str(cluster.members[2].id) not in page, path


def test_a_cluster_that_replaces_a_machine_is_live_not_queued(client, login_as, cluster, db_session) -> None:
    for row in cluster.members[:2]:
        row.state = ComputeJobState.RUNNING
    cluster.state = ComputeClusterState.REPLACING
    db_session.flush()
    login_as(ADMIN_SUB)
    page = client.get("/admin/live").text
    assert re.search(r"<dt>Queued</dt><dd>0</dd>", page) and "Replacing" in page
    assert "lost at least one" in client.get("/admin/compute/queue").text


def test_each_machine_has_its_page_and_cancelling_ends_all(client, login_as, project, cluster, db_session) -> None:
    login_as(MEMBER_SUB)
    second = cluster.members[1]
    page = client.get(f"/projects/{project.id}/compute/{second.id}").text
    assert "Command of machine 2" in page and "python work.py" in page
    assert '<strong aria-current="true">Machine 2</strong>' in page
    token = {"csrf_token": get_csrf_token(page)}
    client.post(f"/projects/{project.id}/compute/{second.id}/cancel", data=token)
    db_session.refresh(cluster)
    assert cluster.state is ComputeClusterState.CANCELLED
    rows = db_session.scalars(sa.select(ComputeJob).execution_options(populate_existing=True))
    assert {row.state for row in rows} == {ComputeJobState.CANCELLED}
    assert "/cancel" not in client.get(f"/projects/{project.id}/compute/{second.id}").text


def test_no_page_or_answer_shows_an_address(client, login_as, project, cluster, db_session) -> None:
    first = cluster.members[0]
    row = ComputeInstance(
        job_id=first.id,
        attempt=1,
        provider="partner",
        label="krater-job-partner-x-1",
        interruptible=True,
        state=ComputeInstanceState.RUNNING,
        provider_offer_id="m",
        gpu_name="RTX 3090",
        gpu_microusd=150_000,
        disk_microusd=0,
    )
    db_session.add(row)
    db_session.flush()
    address = {"address": "10.77.1.9", "prefix": 24, "mbps": 1000}
    link = ComputeClusterLink(
        instance_id=row.id, cluster_id=cluster.id, round=1, public_key="k" * 44, addresses=[address], joined_at=NOW
    )
    db_session.add(link)
    db_session.flush()
    login_as(MEMBER_SUB)
    where = f"/projects/{project.id}/compute"
    answers = [client.get(where), client.get(f"{where}/{first.id}")]
    answers.append(client.get(f"/api/v1/jobs/{first.id}", headers=_as(MEMBER_SUB)))
    for answer in answers:
        assert answer.status_code == 200 and "10.77." not in answer.text and "k" * 44 not in answer.text


def test_strangers_see_none_of_it(client: TestClient, login_as, project, cluster) -> None:
    login_as(OTHER_MEMBER_SUB)
    second = cluster.members[1].id
    assert client.get(f"/projects/{project.id}/compute/{second}").status_code in (403, 404)
    assert client.get(f"/api/v1/jobs/{second}", headers=_as(OTHER_MEMBER_SUB)).status_code in (403, 404)


def test_a_cluster_has_one_priority(client: TestClient, login_as, cluster, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute/queue").text
    data = {"priority": "5", "reason": "Deadline", "csrf_token": get_csrf_token(page)}
    saved = client.post(f"/admin/compute/queue/{cluster.members[0].id}", data=data).text
    assert f"Saved: {cluster.name} has Highest priority." in saved  # the whole job, not its machine 1
    rows = db_session.scalars(sa.select(ComputeJob).execution_options(populate_existing=True)).all()
    assert [row.queue_priority for row in rows] == [5, 5, 5]
    assert len(queue_priority.queue(db_session)) == 1


def test_the_pages_say_what_is_held_for_it(client: TestClient, login_as, project, cluster, db_session) -> None:
    cluster.held_machines, cluster.starts_by = 2, datetime.now(UTC) + timedelta(hours=5)
    db_session.flush()
    login_as(MEMBER_SUB)
    assert (
        "2 machines are set aside for it" in client.get(f"/projects/{project.id}/compute/{cluster.members[0].id}").text
    )
    login_as(ADMIN_SUB)
    assert "2 machines set aside for it" in client.get("/admin/compute/queue").text


def _provider_form(page: str, **fields: str) -> dict[str, str]:
    base = {"price_multiplier": "1", "transfer_cap": "", "reason": "Pilot", "cluster_rules": "1"}
    return {**base, **fields, "csrf_token": get_csrf_token(page)}


def test_an_admin_sets_what_krater_may_do_for_clusters(client: TestClient, login_as, off, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    assert "Most machines of one job" in page and page.count('name="cluster_rules"') == 1  # only partner compute
    where = "/admin/compute/providers/partner"

    client.post(where, data=_provider_form(page, max_cluster_machines="12", cluster_stops_to_start="on"))
    own = provider_settings.get(db_session, "partner")
    assert not own.cluster_wait_is_free
    assert own.max_cluster_machines == 12 and own.cluster_stops_to_start
    assert not own.cluster_holds_machines and not own.cluster_stops_to_replace
    audit = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == provider_settings.AUDIT_UPDATE)).all()
    assert audit[-1].reason == "Pilot" and audit[-1].payload["after"]["max_cluster_machines"] == 12

    # A page from before these settings doesn't clear them.
    old = {k: v for k, v in _provider_form(page).items() if k != "cluster_rules"}
    client.post(where, data=old)
    assert provider_settings.get(db_session, "partner") == own

    for wrong in ("1", "65", "all"):
        bad = client.post(where, data=_provider_form(page, max_cluster_machines=wrong))
        assert bad.status_code == 422 and f'name="max_cluster_machines" value="{wrong}"' in bad.text
    refused = client.post("/admin/compute/providers/vast", data=_provider_form(page, max_cluster_machines="4"))
    assert refused.status_code == 422


def test_a_waiting_clusters_page_tells_admins_of_machines_that_get_no_clusters(
    client: TestClient, login_as, project, cluster, db_session
) -> None:
    def _machine(key: str, **changes) -> None:
        now = datetime.now(UTC)
        has = {"gpu_name": "RTX 3090", "num_gpus": 2, "token_sha256": key * 8, "cluster_benched_at": now, **changes}
        seen = {"first_seen_at": now, "last_seen_at": now, **{k: has.pop(k) for k in ("last_seen_at",) if k in has}}
        db_session.add(PartnerMachine(site_code="PTN-1234", machine_key=key, **seen, **has))
        db_session.flush()

    for job in cluster.members:
        job.gpu_names, job.num_gpus, job.min_gpu_ram_gb = ["RTX 3090"], 2, None
    cluster.state = ComputeClusterState.QUEUED
    _machine("m-fine", cluster_benched_at=None)
    _machine("m-small", num_gpus=1)
    _machine("m-other", gpu_name="RTX 4090")
    _machine("m-gone", last_seen_at=datetime.now(UTC) - timedelta(hours=1))
    _machine("m-away", available=False)
    _machine("m-new", token_sha256=None)
    where = f"/projects/{project.id}/compute/{cluster.members[0].id}"
    login_as(ADMIN_SUB)
    assert "kept-from-clusters" not in client.get(where).text
    _machine("m-1")
    assert "One machine that fits is there but gets no such jobs" in client.get(where).text
    _machine("m-2")
    assert "2 machines that fit are there but get no such jobs" in client.get(where).text
    login_as(MEMBER_SUB)
    assert "kept-from-clusters" not in client.get(where).text
    cluster.state = ComputeClusterState.RUNNING
    db_session.flush()
    login_as(ADMIN_SUB)
    assert "kept-from-clusters" not in client.get(where).text


def test_only_admins_see_which_machines_lack_the_disk(
    client: TestClient, login_as, off, db_session, project, cluster
) -> None:
    now = datetime.now(UTC)
    for job in cluster.members:
        job.gpu_names, job.num_gpus, job.min_gpu_ram_gb, job.disk_gb = ["RTX 3090"], 2, None, 64
    cluster.state = ComputeClusterState.QUEUED
    for key, disk in (("m-full", 40), ("m-fine", 300)):
        db_session.add(
            PartnerMachine(
                site_code="PTN-1234",
                machine_key=key,
                gpu_name="RTX 3090",
                num_gpus=2,
                disk_free_gb=disk,
                token_sha256=key.ljust(64, "0"),
                first_seen_at=now,
                last_seen_at=now,
            )
        )
    db_session.flush()
    where = f"/projects/{project.id}/compute/{cluster.members[0].id}"

    login_as(ADMIN_SUB)
    page = client.get(where).text
    assert "One machine has too little free disk" in page and "PTN-1234/m-full" in page and "m-fine" not in page
    login_as(MEMBER_SUB)
    page = client.get(where).text
    assert "without-disk" not in page and "m-full" not in page and "PTN-" not in page


def test_an_admin_lets_clusters_use_a_machine_again(client: TestClient, login_as, off, db_session) -> None:
    machine = PartnerMachine(
        site_code="PTN-1234",
        machine_key="m-1",
        gpu_name="RTX 3090",
        num_gpus=2,
        first_seen_at=NOW,
        last_seen_at=NOW,
        cluster_benched_at=NOW,
    )
    db_session.add(machine)
    db_session.flush()
    where = f"/admin/compute/partner/machines/{machine.id}/clear"
    login_as(MEMBER_SUB)
    token = get_csrf_token(client.get("/account/ssh-keys").text)
    assert client.post(where, data={"reason": "x", "csrf_token": token}).status_code == 403

    login_as(ADMIN_SUB)
    page = client.get("/admin/compute/partner").text
    assert "Not for clusters" in page
    token = get_csrf_token(page)
    client.post(where, data={"reason": " ", "csrf_token": token})
    db_session.refresh(machine)
    assert machine.cluster_benched_at is not None
    client.post(where, data={"reason": "New cable", "csrf_token": token})
    db_session.refresh(machine)
    assert machine.cluster_benched_at is None and machine.cluster_cleared_at is not None
    assert "Not for clusters" not in client.get("/admin/compute/partner").text
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "partner_machine_cleared"))
    assert event.reason == "New cable"


def test_the_partner_page_says_that_a_machine_is_left_out(
    client: TestClient, login_as, off, db_session, monkeypatch
) -> None:
    now = datetime.now(UTC)
    seen = {"first_seen_at": now, "last_seen_at": now, "token_sha256": "a" * 64, "token_at": now}
    db_session.add(PartnerMachine(site_code="PTN-1234", machine_key="m-1", gpu_name="RTX 3090", num_gpus=2, **seen))
    db_session.flush()
    login_as(ADMIN_SUB)
    assert "Left out" not in client.get("/admin/compute/partner").text
    until = {"PTN-1234/m-1": now + timedelta(hours=5)}
    monkeypatch.setattr("krater.compute.scheduler.bad_machines", lambda session, provider, now: until)
    page = client.get("/admin/compute/partner").text
    assert "Left out" in page and "Use this machine again" in page and "Not for clusters" not in page


def test_only_admins_see_how_fast_a_clusters_links_are(client, login_as, project, cluster, db_session) -> None:
    cluster.state = ComputeClusterState.RUNNING
    now = datetime.now(UTC)
    for job in cluster.members[:2]:
        number = job.cluster_number
        row = ComputeInstance(
            job_id=job.id,
            attempt=1,
            provider="partner",
            label=f"krater-job-partner-x-{number}",
            interruptible=True,
            state=ComputeInstanceState.RUNNING,
            provider_offer_id="m",
            gpu_name="RTX 3090",
            gpu_microusd=150_000,
            disk_microusd=0,
        )
        db_session.add(row)
        db_session.flush()
        peer = {"machine": 3 - number, "in_bps": number * 100 * 2**20, "out_bps": number * 50 * 2**20}
        other = {"machine": 3, "in_bps": number * 10 * 2**20, "out_bps": 0}
        db_session.add(
            ComputeClusterLink(
                instance_id=row.id,
                cluster_id=cluster.id,
                round=cluster.round,
                public_key="k" * 44,
                addresses=[{"address": f"10.77.1.{number}", "prefix": 24, "mbps": 1000}],
                speeds=[peer, other],
                reported_at=now,
                joined_at=now,
            )
        )
    db_session.flush()
    page = f"/projects/{project.id}/compute/{cluster.members[0].id}"

    login_as(ADMIN_SUB)
    seen = client.get(page).text
    assert "Links in" in seen and "110.0 MB/s" in seen and "220.0 MB/s" in seen
    assert "Slowest link: machines 1 and 3, 10.0 MB/s" in seen and "10.77." not in seen
    assert "Private addresses" in seen and "Public addresses" not in seen
    for link in db_session.scalars(sa.select(ComputeClusterLink)):
        link.addresses = [{**link.addresses[0], "address": link.addresses[0]["address"].replace("10.77.1", "44.66.0")}]
    db_session.flush()
    seen = client.get(page).text
    assert "1 of 1 link between the machines uses public addresses" in seen and "44.66." not in seen
    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        answer = client.get(page)
        assert answer.status_code == 200
        assert "Links in" not in answer.text and "Slowest link" not in answer.text and "MB/s" not in answer.text
        assert "link-addresses" not in answer.text and "ublic addresses" not in answer.text
    assert "speeds" not in client.get(f"/api/v1/jobs/{cluster.members[0].id}", headers=_as(MEMBER_SUB)).text


def test_the_page_and_the_api_say_what_a_preparing_machine_does(
    client, login_as, project, cluster, monkeypatch
) -> None:
    login_as(MEMBER_SUB)
    monkeypatch.setattr("krater.compute.preparing.words", lambda session, job: "It fetches files.")
    job = cluster.members[0]
    assert "Nothing yet. It fetches files. The output" in client.get(f"/projects/{project.id}/compute/{job.id}").text
    logs = f"/api/v1/jobs/{job.id}/logs"
    assert client.get(logs, headers=_as(MEMBER_SUB)).json()["preparing"] == "It fetches files."
    assert client.get(f"{logs}?attempt=7", headers=_as(MEMBER_SUB)).json()["preparing"] is None


def test_a_machines_command_of_several_lines_has_no_carriage_returns(client, login_as, project, db_session, on) -> None:
    login_as(MEMBER_SUB)
    data = {**PARTNER_FORM, "machines": "2", "command_machine": ["1"], "machine_command": ["cd /app\r\nbash main.sh"]}
    data["csrf_token"] = get_csrf_token(client.get(f"/projects/{project.id}/compute/new").text)
    client.post(f"/projects/{project.id}/compute", data=data)
    assert _clusters(db_session)[0].members[0].command == "cd /app\nbash main.sh"


def test_each_machine_of_a_smoke_test_knows_the_sweep(client, login_as, project, db_session, on) -> None:
    login_as(MEMBER_SUB)
    data = {**PARTNER_FORM, "machines": "2", "smoke": "on", "copies": "3", "command": "python train.py"}
    data["csrf_token"] = get_csrf_token(client.get(f"/projects/{project.id}/compute/new").text)
    client.post(f"/projects/{project.id}/compute", data=data)
    for machine in _clusters(db_session)[0].members:
        again = client.get(f"/projects/{project.id}/compute/new?from={machine.id}").text
        assert ">python train.py</textarea>" in again and 'name="copies" value="3"' in again.replace(
            ' inputmode="numeric"', ""
        )
        assert "count = 3" in client.get(f"/projects/{project.id}/compute/{machine.id}/job.toml").text
