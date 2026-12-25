"""The partner agent's API, `POST /partner/v1/poll` (`krater.web.routers.partner_agent`)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from krater.config import get_settings
from krater.models import ComputeProviderSettings, PartnerAssignment, PartnerMachine
from tests.partner.support import CODE, TOKEN, site_entry

BODY = {
    "machine": "m-1",
    "gpus": [{"name": "NVIDIA GeForce RTX 3090", "memory_mb": 24_576}] * 2,
    "cuda": "12.4",
    "disk_free_gb": 380,
}


@pytest.fixture
def sites_file(tmp_path, monkeypatch):
    path = tmp_path / "partner-sites.json"
    path.write_text(json.dumps({"sites": [site_entry()]}))
    monkeypatch.setattr(get_settings(), "partner_sites_file", str(path))
    return path


def _poll(client, body=BODY, token=TOKEN):
    return client.post("/partner/v1/poll", json=body, headers={"Authorization": f"Bearer {token}"})


def test_an_agent_polls_and_its_machine_is_recorded(client, db_session, sites_file) -> None:
    response = _poll(client)

    assert response.status_code == 200
    assert response.json()["jobs"] == [] and response.json()["poll_seconds"] == 30
    machine = db_session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == "m-1"))
    assert (machine.site_code, machine.gpu_name, machine.num_gpus, machine.gpu_ram_mb) == (CODE, "RTX 3090", 2, 24_576)


def test_a_job_comes_with_a_link_to_its_sif_that_nothing_may_cache(client, db_session, sites_file, monkeypatch) -> None:
    _poll(client)
    db_session.execute(sa.update(PartnerMachine).values(token_sha256=hashlib.sha256(b"its own").hexdigest()))
    launch = {"project": str(uuid.uuid4()), "image": "python:3.12", "bootstrap": "true", "box": False}
    launch |= {"runner_sha256": "b" * 64, "sif_key": "images/one.sif", "sif_sha256": "a" * 64, "sif_bytes": 7}
    machine = db_session.scalar(sa.select(PartnerMachine))
    db_session.add(
        PartnerAssignment(
            machine_id=machine.id, label="job", gpu_indexes=[0], disk_gb=32, launch=launch, created_at=datetime.now(UTC)
        )
    )
    db_session.flush()
    runner = sites_file.parent / "runner"
    runner.write_bytes(b"the runner Krater serves now")
    monkeypatch.setattr(get_settings(), "compute_runner_binary_path", str(runner))

    response = _poll(client, token="its own")

    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    [job] = response.json()["jobs"]
    assert job["runner_sha256"] == hashlib.sha256(runner.read_bytes()).hexdigest()
    assert (job["sif"]["sha256"], job["sif"]["bytes"]) == ("a" * 64, 7)
    assert "images/one.sif" in job["sif"]["url"]


def test_a_job_uses_another_server_of_the_relay_only_once_an_admin_has_turned_that_on(
    client, db_session, sites_file
) -> None:
    _poll(client)
    db_session.execute(sa.update(PartnerMachine).values(token_sha256=hashlib.sha256(b"its own").hexdigest()))
    launch = {"project": str(uuid.uuid4()), "image": "python:3.12", "bootstrap": "true", "box": False}
    launch |= {"runner_sha256": "b" * 64, "sif_key": "images/one.sif", "sif_sha256": "a" * 64, "sif_bytes": 7}
    machine = db_session.scalar(sa.select(PartnerMachine))
    db_session.add(
        PartnerAssignment(
            machine_id=machine.id, label="job", gpu_indexes=[0], disk_gb=32, launch=launch, created_at=datetime.now(UTC)
        )
    )
    db_session.flush()

    def _told(servers) -> tuple:
        answer = _poll(client, {**BODY, "relays": servers}, token="its own").json()
        return answer["relays"], answer["jobs"][0]["relays"]

    assert _told(2) == (None, None)  # the machine knows two, and nobody has turned the second on
    row = ComputeProviderSettings(provider="partner", relay_shares=[0, 100])
    db_session.add(row)
    db_session.flush()
    assert _told(2) == ([1, 0], [1, 0])
    for one in (1, 0, 9, "2", True, None):  # an agent with one server, an older one, or nonsense
        assert _told(one) == (None, None)


def _ask(client, sum_, token=TOKEN, **change):
    body = {**BODY, **change, "token_sha256": sum_}
    return client.post("/partner/v1/token", json=body, headers={"Authorization": f"Bearer {token}"})


def test_an_agent_asks_for_its_machines_token(client, db_session, sites_file) -> None:
    sum_ = hashlib.sha256(b"its own").hexdigest()

    response = _ask(client, sum_)

    assert response.status_code == 200 and response.json() == {"state": "waiting"}
    assert db_session.scalar(sa.select(PartnerMachine)).asked_sha256 == sum_
    assert _poll(client, token="its own").status_code == 403


def test_asking_needs_the_sites_token_and_a_readable_sum(client, db_session, sites_file) -> None:
    assert _ask(client, "a" * 64, token="not-the-token").status_code == 403
    assert client.post("/partner/v1/token", json=BODY).status_code == 403
    for wrong in (None, "", "A" * 64, "a" * 63, "a" * 64 + "\n", 7):
        response = _ask(client, wrong)
        assert response.status_code == 422 and "token_sha256" in response.json()["fields"]
    assert _ask(client, "a" * 64, gpus=[]).status_code == 422


def test_with_a_sites_file_that_cant_be_read_nobody_gets_a_token(client, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(get_settings(), "partner_sites_file", str(tmp_path / "missing.json"))

    assert _ask(client, "a" * 64).status_code == 503


def test_a_wrong_or_missing_token_is_refused(client, sites_file) -> None:
    assert _poll(client, token="not-the-token").status_code == 403
    assert client.post("/partner/v1/poll", json=BODY).status_code == 403


def test_a_body_that_isnt_json_is_refused_like_an_empty_one(client, sites_file) -> None:
    for body in (b"{", b"[1]", b"\xff", b"[" * 1_000_000):  # the last is too deep for Python to read
        assert client.post("/partner/v1/poll", content=body).status_code == 403
        assert client.post("/partner/v1/token", content=body).status_code == 403
        assert client.post("/runner/v1/heartbeat", content=body).status_code == 403


def test_an_ended_sites_token_is_refused(client, sites_file) -> None:
    sites_file.write_text(json.dumps({"sites": [site_entry(ended=True)]}))

    assert _poll(client).status_code == 403


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"machine": "host.example.com/../x"}, "machine"),
        ({"machine": "m-1\n"}, "machine"),
        ({"gpus": [{"name": " "}]}, "gpus"),
        ({"gpus": []}, "gpus"),
        ({"gpus": [{"name": "RTX 3090"}, {"name": "RTX 4090"}]}, "gpus"),
        ({"jobs": [{"id": "not-a-uuid", "phase": "running"}]}, "jobs"),
        ({"jobs": [{"id": "00000000-0000-0000-0000-000000000001", "phase": "dancing"}]}, "jobs"),
    ],
)
def test_a_body_krater_cant_read_is_refused_by_field(client, sites_file, change, field) -> None:
    response = _poll(client, {**BODY, **change})

    assert response.status_code == 422
    assert field in response.json()["fields"]


def test_a_job_krater_doesnt_know_is_told_to_stop(client, sites_file) -> None:
    unknown = "00000000-0000-0000-0000-000000000001"

    response = _poll(client, {**BODY, "jobs": [{"id": unknown, "phase": "running"}]})

    assert response.json()["stop"] == [unknown]


def test_without_a_sites_file_the_api_is_off(client, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "partner_sites_file", "")

    assert _poll(client).status_code == 403


@pytest.mark.parametrize("available", ["false", 0, None])
def test_available_must_be_true_or_false(client, sites_file, available) -> None:
    response = _poll(client, {**BODY, "available": available})

    assert response.status_code == 422 and "available" in response.json()["fields"]


def test_figures_out_of_range_are_dropped_not_a_server_error(client, db_session, sites_file) -> None:
    gpus = [{"name": "NVIDIA GeForce RTX 3090", "memory_mb": 10**12}]

    assert _poll(client, {**BODY, "gpus": gpus, "disk_free_gb": 10**12}).status_code == 200

    machine = db_session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == "m-1"))
    assert machine.disk_free_gb is None and machine.gpu_ram_mb is None


def test_a_site_may_register_only_so_many_machines(client, sites_file, monkeypatch) -> None:
    from krater.partner import agent

    monkeypatch.setattr(agent, "MAX_MACHINES", 1)
    assert _poll(client).status_code == 200
    assert _poll(client).status_code == 200  # the same machine again

    response = _poll(client, {**BODY, "machine": "m-2"})

    assert response.status_code == 422 and "machine" in response.json()["fields"]


def test_text_postgres_cant_store_is_cleaned_not_an_error(client, sites_file, db_session) -> None:
    gpus = [{"name": "Some \udcffGPU", "memory_mb": 24_576}]
    jobs = [{"id": str(uuid.uuid4()), "phase": "running", "detail": "\ud800 half a character"}]
    body = {**BODY, "gpus": gpus, "cuda": "12\udcff.4", "agent_version": "\udcff", "jobs": jobs}

    # As bytes, since httpx can't write such text itself.
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    assert client.post("/partner/v1/poll", content=json.dumps(body), headers=headers).status_code == 200
    machine = db_session.scalar(sa.select(PartnerMachine))
    assert (machine.gpu_name, machine.cuda, machine.agent_version) == ("Some GPU", "12.4", None)


def test_a_nul_in_the_agents_text_is_dropped_not_a_server_error(client, db_session, sites_file) -> None:
    gpus = [{"name": "Some\x00 GPU", "memory_mb": 24_576}]

    assert _poll(client, {**BODY, "gpus": gpus, "cuda": "12\x00.4", "agent_version": "\x00"}).status_code == 200

    machine = db_session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == "m-1"))
    assert (machine.gpu_name, machine.cuda, machine.agent_version) == ("Some GPU", "12.4", None)


@pytest.mark.parametrize(
    "use",
    [
        '"busy"',
        "[1]",
        '{"age_seconds": NaN, "cpu_percent": 1}',
        '{"age_seconds": 1e400}',
        '{"age_seconds": 1, "cpu_percent": Infinity, "mem_bytes": 1' + "0" * 400 + "}",
        '{"age_seconds": 1, "gpus": [{"index": 0, "util": 1' + "0" * 400 + "}]}",
    ],
)
def test_a_use_that_makes_no_sense_never_fails_a_poll(client, sites_file, use) -> None:
    body = json.dumps(BODY)[:-1] + f', "use": {use}}}'
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

    assert client.post("/partner/v1/poll", content=body, headers=headers).status_code == 200
