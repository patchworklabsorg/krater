"""The runner's HTTP API (`/runner/v1/...`): token auth, start, heartbeat, exit, and checkpoint URLs."""

from __future__ import annotations

import dataclasses
import hashlib
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.compute import runner_api
from krater.config import get_settings
from krater.db import get_session
from krater.models import ComputeEvent, ComputeInstance, ComputeJobKind, ComputeJobState
from krater.services import compute_jobs
from krater.storage import FakeObjectStore
from tests.compute.test_scheduler import NOW, _instance, _pass, _submit, _token


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.runner.get_compute_store", lambda: store)
    return store


@pytest.fixture
def http(app, db_session):
    app.dependency_overrides[get_session] = lambda: db_session
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def machine(db_session, member, project, client, fake):  # noqa: F811
    """A rented, running machine: (job, instance row, its runner token)."""
    job = _submit(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=5))
    return job, row, _token(fake, row)


@pytest.fixture
def vast_mode(monkeypatch) -> None:
    """The active provider is Vast, as in production (the tests' default is compute off)."""
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _started(db_session, job) -> ComputeEvent:
    return db_session.scalars(
        sa.select(ComputeEvent)
        .where(ComputeEvent.job_id == job.id, ComputeEvent.kind == "runner_started")
        .order_by(ComputeEvent.at.desc(), ComputeEvent.id.desc())
    ).first()


def test_a_slow_start_says_where_the_time_went(http, db_session, machine) -> None:
    job, _, token = machine
    before = {"setup_seconds": 75, "waited_seconds": 240, "tries": 4, "failed": "no answer"}

    assert http.post("/runner/v1/start", headers=_auth(token), json=before).status_code == 200

    event = _started(db_session, job)
    assert event.message == (
        "The runner started. The machine took 75 seconds to get ready. "
        "It couldn't reach Krater for 240 seconds before that."
    )
    assert {name: event.payload[name] for name in before} == before


@pytest.mark.parametrize(
    "before",
    [
        {"setup_seconds": 8, "waited_seconds": 0, "tries": 0, "failed": ""},
        {"setup_seconds": -1, "waited_seconds": "240", "tries": True, "failed": "dial tcp 10.0.0.7: i/o timeout"},
        {"setup_seconds": 10**9, "waited_seconds": 10**9, "tries": 10**9, "failed": ["connect"]},
    ],
)
def test_a_quick_start_or_nonsense_about_it_adds_no_words(http, db_session, machine, before) -> None:
    job, _, token = machine

    assert http.post("/runner/v1/start", headers=_auth(token), json=before).status_code == 200

    event = _started(db_session, job)
    assert event.message == "The runner started."
    assert "failed" not in event.payload


def test_a_start_whose_answer_got_lost_is_no_resume(http, machine) -> None:
    _, row, token = machine

    first = http.post("/runner/v1/start", headers=_auth(token), json={"waited_seconds": 0, "tries": 0})
    again = http.post(
        "/runner/v1/start", headers=_auth(token), json={"waited_seconds": 17, "tries": 1, "failed": "no answer"}
    )
    assert first.json()["resumed"] is again.json()["resumed"] is False
    assert row.runner_starts == 1

    restarted = http.post("/runner/v1/start", headers=_auth(token), json={"waited_seconds": 0, "tries": 0})
    assert restarted.json()["resumed"] is True
    assert row.runner_starts == 2


def test_start_tells_the_runner_its_command_and_whether_it_resumes(http, machine) -> None:
    job, row, token = machine

    first = http.post("/runner/v1/start", headers=_auth(token))
    second = http.post("/runner/v1/start", headers=_auth(token))

    assert first.status_code == 200
    assert first.json()["command"] == "python train.py"
    assert first.json()["resumed"] is False
    assert first.json()["job_id"] == str(job.id)
    assert second.json()["resumed"] is True  # the container restarted on the same machine
    assert row.runner_starts == 2


def test_start_tells_the_runner_when_to_stop_its_machine_without_krater(http, machine, vast_mode) -> None:
    _, row, token = machine

    info = http.post("/runner/v1/start", headers=_auth(token)).json()

    assert info["self_stop_after_seconds"] == 180 * 60
    assert info["vast_instance_id"] == int(row.provider_instance_id)  # the wire name the runner reads
    assert info["vast_api_url"] == "https://console.vast.ai"
    # The provider-neutral descriptor, with the id as a string; the legacy fields above stay for deployed runners.
    assert info["self_stop"] == {
        "method": "vast_api",
        "url": "https://console.vast.ai",
        "instance_id": row.provider_instance_id,
    }
    assert isinstance(info["self_stop"]["instance_id"], str)


def test_a_provider_that_cannot_stop_itself_sends_no_self_stop(http, machine, monkeypatch, vast_mode) -> None:
    _, _, token = machine
    vast = providers.registered()["vast"]
    monkeypatch.setitem(
        providers._REGISTRY,
        "vast",
        dataclasses.replace(
            vast, self_stop_method=None, capabilities=dataclasses.replace(vast.capabilities, self_stop=False)
        ),
    )

    info = http.post("/runner/v1/start", headers=_auth(token)).json()

    assert info["self_stop"] is None
    assert info["self_stop_after_seconds"] == -1


def test_a_shutdown_provider_sends_the_shutdown_method(http, machine, monkeypatch, vast_mode) -> None:
    _, _, token = machine
    vast = providers.registered()["vast"]
    monkeypatch.setitem(providers._REGISTRY, "vast", dataclasses.replace(vast, self_stop_method="shutdown"))

    info = http.post("/runner/v1/start", headers=_auth(token)).json()

    assert info["self_stop"] == {"method": "shutdown"}
    assert info["self_stop_after_seconds"] == 180 * 60


def test_a_wrong_or_missing_token_is_refused(http, machine) -> None:
    assert http.post("/runner/v1/start").status_code == 403
    assert http.post("/runner/v1/start", headers=_auth("not-a-token")).status_code == 403
    # Never from a query string.
    _, _, token = machine
    assert http.post(f"/runner/v1/start?token={token}").status_code == 403


def test_heartbeat_records_and_says_when_to_stop(http, machine, db_session, member) -> None:  # noqa: F811
    job, row, token = machine

    response = http.post("/runner/v1/heartbeat", headers=_auth(token), json={"gpu_util": 97.5, "sessions": 1, "x": 1})
    answer = response.json()
    assert answer.pop("limit")["why"] == "max runtime of 480 minutes"
    assert answer == {"stop": False, "sync": False}
    assert row.last_heartbeat == {"gpu_util": 97.5, "sessions": 1}

    compute_jobs.cancel_job(db_session, member, job=job, now=NOW + timedelta(minutes=6))
    assert http.post("/runner/v1/heartbeat", headers=_auth(token), json={}).json() == {"stop": True, "sync": False}


def test_exit_finishes_the_job_once(http, machine) -> None:
    job, row, token = machine

    assert http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": 0}).json() == {"state": "succeeded"}
    again = http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": 3})

    assert again.json() == {"state": "succeeded"}
    assert job.state is ComputeJobState.SUCCEEDED and job.exit_code == 0
    assert http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": "x"}).status_code == 422


def test_a_job_that_could_not_be_set_up_says_why(http, machine) -> None:
    job, row, token = machine

    body = {"exit_code": 125, "setup_error": "copying the job's inputs failed:\n storage answered 503." + "x" * 900}
    assert http.post("/runner/v1/exit", headers=_auth(token), json=body).json() == {"state": "failed"}

    assert job.state_reason.startswith("It never started: copying the job's inputs failed: storage answered 503.")
    assert len(job.state_reason) < 600 and "checkpoints" not in job.state_reason


def test_a_resumed_job_that_could_not_be_set_up_says_its_checkpoints_are_kept(http, machine) -> None:
    job, row, token = machine
    row.attempt = 2

    body = {"exit_code": 125, "setup_error": "restoring the job's checkpoints failed: timeout"}
    http.post("/runner/v1/exit", headers=_auth(token), json=body)

    assert job.state_reason == (
        "It never started: restoring the job's checkpoints failed: timeout. Its checkpoints are kept: see its files."
    )


def test_a_setup_error_that_is_not_text_is_ignored(http, machine) -> None:
    job, row, token = machine

    http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": 125, "setup_error": ["x"]})

    assert job.state_reason == "The command exited with code 125."


def test_a_smoke_tests_runner_says_its_stop_was_the_tests_end(http, db_session, member, project, client, fake) -> None:  # noqa: F811
    job = _submit(db_session, member, project, smoke_minutes=5)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=5))
    token = _token(fake, row)

    assert http.post("/runner/v1/start", headers=_auth(token)).json()["smoke_seconds"] == 300
    answer = http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": 143, "smoke_stopped": True})

    assert answer.json() == {"state": "succeeded"}
    assert job.state_reason == "Smoke test passed: the command ran 5 minutes without failing."


def test_a_failing_command_fails_the_job_and_the_machine_is_destroyed(http, machine, db_session, client, fake) -> None:  # noqa: F811
    job, row, token = machine

    http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": 2})
    _pass(db_session, client, NOW + timedelta(minutes=6))

    assert job.state is ComputeJobState.FAILED and "code 2" in job.state_reason
    assert fake.instances == {}
    # The destroyed machine's token is dead.
    assert http.post("/runner/v1/heartbeat", headers=_auth(token), json={}).status_code == 403


def test_small_uploads_get_one_url_and_big_ones_get_parts(http, machine, store) -> None:
    job, row, token = machine

    small = http.post("/runner/v1/files/checkpoints/upload", headers=_auth(token), json={"name": "s.pt", "size": 10})
    big = http.post(
        "/runner/v1/files/checkpoints/upload",
        headers=_auth(token),
        json={"name": "dir/big.pt", "size": runner_api.PART_BYTES * 2 + 1},
    )

    prefix = f"projects/{job.project_id}/jobs/{job.id}/checkpoints/"
    assert small.json()["url"].startswith(f"fake://krater-storage/{prefix}s.pt?put&length=10&")
    assert len(big.json()["parts"]) == 3
    # Each part URL is signed for its own size; the last one is the remainder.
    assert f"length={runner_api.PART_BYTES}&" in big.json()["parts"][0]
    assert "partNumber=3&length=1&" in big.json()["parts"][2]
    assert big.json()["part_bytes"] == runner_api.PART_BYTES
    done = http.post(
        "/runner/v1/files/checkpoints/complete",
        headers=_auth(token),
        json={"name": "dir/big.pt", "upload_id": big.json()["upload_id"], "etags": ['"a"', '"b"', '"c"']},
    )
    assert done.json() == {"ok": True}
    listed = http.post("/runner/v1/files/checkpoints/list", headers=_auth(token)).json()["files"]
    assert [f["name"] for f in listed] == ["dir/big.pt"]


def test_a_job_only_sees_its_own_files(http, machine, store) -> None:
    job, row, token = machine
    store.put("projects/other/jobs/other/checkpoints/x.pt", content_type="application/octet-stream", size_bytes=1)
    store.put(
        f"projects/{job.project_id}/jobs/{job.id}/outputs/result.json", content_type="application/json", size_bytes=2
    )

    assert http.post("/runner/v1/files/checkpoints/list", headers=_auth(token)).json() == {"files": []}
    outputs = http.post("/runner/v1/files/outputs/list", headers=_auth(token)).json()["files"]
    assert [(f["name"], f["size"]) for f in outputs] == [("result.json", 2)]


def test_storage_is_asked_without_a_lock_or_a_connection(http, machine, store, db_session, monkeypatch) -> None:
    """A slow storage must not keep the project's row lock or a database connection: with many machines saving at once
    no other request got one (staging, 2026-12-24)."""
    _, _, token = machine
    asked = []
    for name in ("list_prefix", "create_multipart_upload", "complete_multipart_upload"):
        real = getattr(store, name)

        def watched(*args, _name=name, _real=real, **kwargs):
            asked.append((_name, db_session.in_transaction()))
            return _real(*args, **kwargs)

        monkeypatch.setattr(store, name, watched)

    def post(what: str, **body) -> dict:
        response = http.post(f"/runner/v1/files/checkpoints/{what}", headers=_auth(token), json=body)
        assert response.status_code == 200, response.text
        return response.json()

    big = runner_api.PART_BYTES + 1
    post("upload-batch", files=[{"name": "a.pt", "size": big}, {"name": "b.pt", "size": 5}])
    upload = post("upload", name="c.pt", size=big)
    post("complete", name="c.pt", upload_id=upload["upload_id"], etags=["one", "two"])
    post("list")
    assert {name for name, _ in asked} == {"list_prefix", "create_multipart_upload", "complete_multipart_upload"}
    assert not [name for name, in_transaction in asked if in_transaction]


def test_upload_names_must_stay_inside_the_jobs_prefix(http, machine, store) -> None:
    _, _, token = machine

    for name in [
        "../x",
        "a/../../x",
        "/abs",
        "a//b",
        "dir/",
        "",
        ".",
        "a/./b",
        "x/.",
        "a\b",
        " lead",
        "tab	x",
        "é.pt",
    ]:
        body = {"name": name, "size": 1}
        response = http.post("/runner/v1/files/checkpoints/upload", headers=_auth(token), json=body)
        assert response.status_code == 422, name


def test_names_ml_tools_write_are_accepted(http, machine, store) -> None:
    _, _, token = machine

    for name in ["epoch=3-step=100.ckpt", "run 2/model.pt", "a+b,c@d~e.bin"]:
        body = {"name": name, "size": 1}
        response = http.post("/runner/v1/files/checkpoints/upload", headers=_auth(token), json=body)
        assert response.status_code == 200, (name, response.text)


def test_unknown_areas_are_refused(http, machine, store) -> None:
    _, _, token = machine

    assert http.post("/runner/v1/files/secrets/list", headers=_auth(token)).status_code == 422


def test_the_runner_binary_is_served_when_built(http, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_runner_binary_path", str(tmp_path / "missing"))
    assert http.get("/runner/v1/krater-runner").status_code == 404

    binary = tmp_path / "krater-runner-linux-amd64"
    binary.write_bytes(b"\x7fELF fake")
    monkeypatch.setattr(get_settings(), "compute_runner_binary_path", str(binary))
    response = http.get("/runner/v1/krater-runner")

    assert response.status_code == 200 and response.content == b"\x7fELF fake"


def test_the_agent_release_names_the_served_program(http, tmp_path, monkeypatch) -> None:
    binary = tmp_path / "krater-runner-linux-amd64"
    monkeypatch.setattr(get_settings(), "compute_runner_binary_path", str(binary))
    release = tmp_path / "agent.json"
    release.write_text('{"version": "1.3.0", "setup_sha256": "' + "a" * 64 + '"}')
    assert http.get("/runner/v1/agent").status_code == 404  # no program

    binary.write_bytes(b"\x7fELF fake")
    response = http.get("/runner/v1/agent")
    assert response.status_code == 200
    assert response.json() == {
        "version": "1.3.0",
        "sha256": hashlib.sha256(b"\x7fELF fake").hexdigest(),
        "setup_sha256": "a" * 64,
    }

    for wrong in ("", "[]", "{}"):
        release.write_text(wrong)
        assert http.get("/runner/v1/agent").status_code == 404


def test_runner_sha256_follows_the_file(tmp_path) -> None:
    from krater.compute import launch

    binary = tmp_path / "runner"
    assert launch.runner_sha256(str(binary)) is None
    binary.write_bytes(b"one")
    first = launch.runner_sha256(str(binary))
    binary.write_bytes(b"two!")
    assert launch.runner_sha256(str(binary)) != first
    assert len(first) == 64


def test_uploads_must_fit_the_projects_storage_quota(http, machine, store, db_session, admin) -> None:  # noqa: F811
    from krater.services import compute_settings

    job, row, token = machine
    compute_settings.set_project_overrides(
        db_session, admin, project=job.project, overrides={"storage_quota_gb": 1}, reason="small"
    )
    gb = 1024**3
    prefix = f"projects/{job.project_id}/jobs/{job.id}/checkpoints/"
    store.put(prefix + "old.pt", content_type="application/octet-stream", size_bytes=gb - 100)

    too_big = http.post(
        "/runner/v1/files/checkpoints/upload", headers=_auth(token), json={"name": "new.pt", "size": 101}
    )
    replacing = http.post(
        "/runner/v1/files/checkpoints/upload", headers=_auth(token), json={"name": "old.pt", "size": gb}
    )

    assert too_big.status_code == 422 and "quota" in too_big.json()["error"]
    assert replacing.status_code == 200  # replacing a file counts only the difference


def test_uploads_in_flight_count_against_the_quota(http, machine, store, db_session, admin) -> None:  # noqa: F811
    from krater.services import compute_settings

    job, row, token = machine
    compute_settings.set_project_overrides(
        db_session, admin, project=job.project, overrides={"storage_quota_gb": 1}, reason="small"
    )
    db_session.commit()
    gb = 1024**3

    def begin(name: str, size: int):
        return http.post("/runner/v1/files/outputs/upload", headers=_auth(token), json={"name": name, "size": size})

    # Neither file is in storage yet: the second must still not get the space the first was promised.
    assert begin("a.bin", gb // 2 + 1).status_code == 200
    second = begin("b.bin", gb // 2)
    assert second.status_code == 422 and "quota" in second.json()["error"]
    # Asking again for the same file replaces its reservation rather than adding to it.
    assert begin("a.bin", gb // 2).status_code == 200
    # Once the first upload lands, it counts once, not as stored plus reserved.
    prefix = f"projects/{job.project_id}/jobs/{job.id}/outputs/"
    store.put(prefix + "a.bin", content_type="application/octet-stream", size_bytes=gb // 2)
    assert begin("b.bin", gb // 2).status_code == 200


def test_a_batch_begins_many_uploads_in_one_call(http, machine, store, db_session) -> None:
    """One call per file, each listing the whole project, was too slow for a box's virtual environment."""
    job, row, token = machine
    files = [{"name": f"venv/lib/f{n}.py", "size": 10} for n in range(300)]
    files.append({"name": "big.bin", "size": runner_api.PART_BYTES + 1})

    response = http.post("/runner/v1/files/workspace/upload-batch", headers=_auth(token), json={"files": files})

    uploads = response.json()["uploads"]
    prefix = f"projects/{job.project_id}/jobs/{job.id}/workspace/"
    assert response.status_code == 200 and len(uploads) == 301
    assert uploads[0] == {"name": "venv/lib/f0.py", "url": uploads[0]["url"]}
    assert uploads[0]["url"].startswith(f"fake://krater-storage/{prefix}venv/lib/f0.py?put&length=10&")
    assert uploads[300]["name"] == "big.bin" and len(uploads[300]["parts"]) == 2
    from krater.models import StorageReservation

    assert db_session.query(StorageReservation).count() == 301


def test_a_batch_refuses_files_one_by_one(http, machine, store, db_session, admin) -> None:  # noqa: F811
    """A bad name, a repeated name or a full quota refuses that file only, as one call per file did."""
    from krater.services import compute_settings

    job, row, token = machine
    compute_settings.set_project_overrides(
        db_session, admin, project=job.project, overrides={"storage_quota_gb": 1}, reason="small"
    )
    db_session.commit()
    gb = 1024**3
    files = [
        {"name": "a.bin", "size": gb // 2},
        {"name": "../escape", "size": 1},
        {"name": "a.bin", "size": 1},
        {"name": "b.bin", "size": gb // 2 + 1},  # a.bin, earlier in the batch, already counts
        {"name": "c.txt", "size": 10},
    ]

    uploads = http.post("/runner/v1/files/outputs/upload-batch", headers=_auth(token), json={"files": files}).json()[
        "uploads"
    ]

    assert [u["name"] for u in uploads] == ["a.bin", "../escape", "a.bin", "b.bin", "c.txt"]
    assert "upload_id" in uploads[0] and "url" in uploads[4]  # a.bin is big enough for parts
    assert "relative path" in uploads[1]["error"]
    assert "twice" in uploads[2]["error"]
    assert "quota" in uploads[3]["error"]
    assert [upload.get("full", False) for upload in uploads[1:4]] == [False, False, True]


def test_a_batch_must_be_a_list_of_names_and_sizes(http, machine, store) -> None:
    _, _, token = machine
    for body in (
        {"files": []},
        {"files": [{"name": "x", "size": 1}] * 501},
        {"files": [{"name": "x", "size": "1"}]},
        {"files": [{"name": "x", "size": True}]},
        {"files": "x"},
        {},
    ):
        response = http.post("/runner/v1/files/checkpoints/upload-batch", headers=_auth(token), json=body)
        assert response.status_code == 422, body


def test_a_batch_cant_touch_inputs_or_go_without_a_token(http, machine, store) -> None:
    _, _, token = machine
    files = {"files": [{"name": "x", "size": 1}]}
    inputs = http.post("/runner/v1/files/inputs/upload-batch", headers=_auth(token), json=files)
    no_token = http.post("/runner/v1/files/workspace/upload-batch", json=files)
    assert inputs.status_code == 403 and no_token.status_code == 403
    assert store.list_prefix("projects/") == []


def test_an_expired_reservation_frees_its_space(http, machine, store, db_session, admin, monkeypatch) -> None:  # noqa: F811
    from krater.services import compute_settings
    from krater.web.routers import runner as runner_routes

    job, row, token = machine
    compute_settings.set_project_overrides(
        db_session, admin, project=job.project, overrides={"storage_quota_gb": 1}, reason="small"
    )
    db_session.commit()
    gb = 1024**3
    body = {"name": "a.bin", "size": gb}
    assert http.post("/runner/v1/files/outputs/upload", headers=_auth(token), json=body).status_code == 200

    later = runner_routes._now() + timedelta(seconds=runner_api.URL_EXPIRES_SECONDS + 1)
    monkeypatch.setattr(runner_routes, "_now", lambda: later)
    body = {"name": "b.bin", "size": gb}
    assert http.post("/runner/v1/files/outputs/upload", headers=_auth(token), json=body).status_code == 200


def test_the_quota_check_reuses_a_projects_listing(http, machine, store, monkeypatch) -> None:
    """Listing a project with 41,980 files took 16.6 s, and every upload listed it (production, 2026-12-14)."""
    from krater.web.routers import runner as runner_routes

    _, _, token = machine
    listed: list[str] = []
    real_list = store.list_prefix
    monkeypatch.setattr(store, "list_prefix", lambda prefix: listed.append(prefix) or real_list(prefix))
    start = runner_routes._now()

    def upload_at(seconds: int, name: str) -> None:
        monkeypatch.setattr(runner_routes, "_now", lambda: start + timedelta(seconds=seconds))
        body = {"name": name, "size": 10}
        assert http.post("/runner/v1/files/logs/upload", headers=_auth(token), json=body).status_code == 200

    upload_at(0, "a.log")
    upload_at(60, "b.log")
    upload_at(runner_api.USAGE_CACHE_SECONDS // 2 - 1, "c.log")
    assert len(listed) == 1
    upload_at(runner_api.USAGE_CACHE_SECONDS // 2, "d.log")  # in time: nobody has to wait for a listing
    assert len(listed) == 2


def test_a_slow_quota_check_doesnt_hold_up_other_requests(http, machine, store, monkeypatch) -> None:
    """The runner's routes ran their blocking work on the event loop: a 16.6 s listing froze every page (2026-12-14)."""
    import threading

    _, _, token = machine
    listing, release = threading.Event(), threading.Event()
    real_list = store.list_prefix

    def slow_list(prefix: str):
        listing.set()
        release.wait(timeout=10)
        return real_list(prefix)

    monkeypatch.setattr(store, "list_prefix", slow_list)
    results: dict[str, int] = {}

    def upload() -> None:
        body = {"name": "a.log", "size": 10}
        results["upload"] = http.post("/runner/v1/files/logs/upload", headers=_auth(token), json=body).status_code

    def page() -> None:
        results["page"] = http.get("/static/icon.svg").status_code

    uploading = threading.Thread(target=upload)
    uploading.start()
    try:
        assert listing.wait(timeout=5)
        other = threading.Thread(target=page)
        other.start()
        other.join(timeout=3)
        assert results.get("page") == 200  # answered while the upload is still listing
    finally:
        release.set()
        uploading.join(timeout=10)
    assert results["upload"] == 200


def test_an_upload_landing_after_the_listing_still_counts_once_its_urls_expire(
    http, machine, store, db_session, admin, monkeypatch
) -> None:  # noqa: F811
    from krater.services import compute_settings
    from krater.web.routers import runner as runner_routes

    job, row, token = machine
    compute_settings.set_project_overrides(
        db_session, admin, project=job.project, overrides={"storage_quota_gb": 1}, reason="small"
    )
    db_session.commit()
    gb = 1024**3
    start = runner_routes._now()

    def begin_at(seconds: int, name: str, size: int):
        monkeypatch.setattr(runner_routes, "_now", lambda: start + timedelta(seconds=seconds))
        body = {"name": name, "size": size}
        return http.post("/runner/v1/files/outputs/upload", headers=_auth(token), json=body)

    assert begin_at(0, "x.bin", gb // 2).status_code == 200
    # Listed before x.bin lands: only its reservation counts it.
    listed_at = runner_api.URL_EXPIRES_SECONDS - 100
    assert begin_at(listed_at, "small.txt", 1).status_code == 200
    prefix = f"projects/{job.project_id}/jobs/{job.id}/outputs/"
    store.put(prefix + "x.bin", content_type="application/octet-stream", size_bytes=gb // 2)
    # x.bin's URLs have expired, but the listing in use is older than its upload.
    late = begin_at(runner_api.URL_EXPIRES_SECONDS + 100, "y.bin", gb // 2)
    assert late.status_code == 422 and "quota" in late.json()["error"]
    # Once listed again, x.bin counts as stored.
    again = begin_at(listed_at + runner_api.USAGE_CACHE_SECONDS, "y.bin", gb // 2)
    assert again.status_code == 422 and "quota" in again.json()["error"]


def test_unfinished_uploads_are_aborted_only_once_their_job_has_ended(http, machine, store, db_session, member) -> None:  # noqa: F811
    from krater.compute import storage_cleanup
    from krater.services import compute_jobs

    job, row, token = machine
    size = runner_api.PART_BYTES + 1
    http.post("/runner/v1/files/checkpoints/upload", headers=_auth(token), json={"name": "big.pt", "size": size})
    store.create_multipart_upload("projects/not-a-project/stray")

    assert storage_cleanup.abort_abandoned_uploads(db_session, store, now=NOW + timedelta(minutes=10)) == 1
    assert len(store.multipart_uploads) == 1  # the running job's upload is kept

    compute_jobs.cancel_job(db_session, member, job=job, now=NOW + timedelta(minutes=10))
    assert storage_cleanup.abort_abandoned_uploads(db_session, store, now=NOW + timedelta(minutes=30)) == 0
    assert storage_cleanup.abort_abandoned_uploads(db_session, store, now=NOW + timedelta(minutes=71)) == 1
    assert store.multipart_uploads == {}


def test_a_members_unfinished_upload_goes_a_day_after_its_newest_part(store, db_session) -> None:  # noqa: F811
    from krater.compute import storage_cleanup

    key = f"projects/{uuid.uuid4()}/inputs/data/big.bin"
    going, left, new = (store.create_multipart_upload(key) for _ in range(3))
    store.last_parts = {going: NOW - timedelta(hours=23), left: NOW - timedelta(hours=25)}

    assert storage_cleanup.abort_abandoned_uploads(db_session, store, now=NOW) == 1
    assert set(store.multipart_uploads) == {going, new}


def test_a_machine_lists_only_the_inputs_its_job_asked_for(http, machine, store, db_session) -> None:
    job, _, token = machine
    job.input_names = ["data/", "vocab.txt"]
    db_session.flush()
    for name, size in (("data/a.csv", 4), ("data/sub/b.csv", 6), ("vocab.txt", 2), ("other.bin", 9)):
        store.put(f"projects/{job.project_id}/inputs/{name}", content_type="", size_bytes=size)

    started = http.post("/runner/v1/start", headers=_auth(token)).json()
    listed = http.post("/runner/v1/files/inputs/list", headers=_auth(token)).json()["files"]

    assert started["inputs"] is True
    assert sorted(f["name"] for f in listed) == ["data/a.csv", "data/sub/b.csv", "vocab.txt"]


def test_a_machine_cant_change_the_projects_inputs(http, machine, store) -> None:
    _, _, token = machine
    upload = http.post("/runner/v1/files/inputs/upload", headers=_auth(token), json={"name": "x", "size": 1})
    complete = http.post(
        "/runner/v1/files/inputs/complete", headers=_auth(token), json={"name": "x", "upload_id": "u", "etags": ["e"]}
    )
    assert upload.status_code == 403 and complete.status_code == 403
    assert store.list_prefix("projects/") == []


def test_a_job_frees_its_own_replaced_checkpoints_and_nothing_else(http, machine, store, db_session) -> None:
    """The runner deletes the stored copy of a checkpoint that the program deleted and replaced (runner/rotate.go)."""
    job, instance, token = machine
    start = http.post("/runner/v1/start", headers=_auth(token), json={})
    assert start.json()["frees_checkpoints"] is True
    source = str(uuid.uuid4())
    job.checkpoint_sources = [source]
    db_session.commit()
    jobs = f"projects/{job.project_id}/jobs"
    own = [
        f"{jobs}/{job.id}/{name}"
        for name in ("checkpoints/ckpt-1.pt", "checkpoints/ckpt-2.pt", "outputs/o-1", "logs/l")
    ]
    first = [f"{jobs}/{source}/checkpoints/{name}" for name in ("ckpt-0.pt", "ckpt-2.pt")]
    for key in own + first:
        store.put(key, content_type="", size_bytes=1)

    def delete(area: str, *names: str):
        return http.post(f"/runner/v1/files/{area}/delete", headers=_auth(token), json={"names": names})

    def left() -> set[str]:
        return {item.key for item in store.list_prefix("projects/")}

    assert [delete(area, "o-1").status_code for area in ("outputs", "logs", "inputs", "workspace")] == [403] * 4
    assert delete("checkpoints", "../outputs/o-1").status_code == 422
    assert left() == {*own, *first}
    # The job that it started from has an older ckpt-2.pt, which the next attempt would get in place of this one.
    assert delete("checkpoints", "ckpt-0.pt", "ckpt-1.pt", "ckpt-2.pt").json() == {"deleted": 1}
    assert left() == {*own[1:], *first}


@pytest.mark.parametrize("why", ["ended", "moved"])
def test_a_machine_that_was_given_up_frees_no_checkpoint(http, machine, store, db_session, why) -> None:
    job, instance, token = machine
    key = f"projects/{job.project_id}/jobs/{job.id}/checkpoints/ckpt-1.pt"
    store.put(key, content_type="", size_bytes=1)
    if why == "ended":
        job.state = ComputeJobState.SUCCEEDED
    else:
        new = {"id": uuid.uuid4(), "attempt": instance.attempt + 1, "label": "the-next-one"}
        new |= {"provider_instance_id": None, "runner_token_hash": None}
        same = {column.key: getattr(instance, column.key) for column in sa.inspect(ComputeInstance).column_attrs}
        db_session.add(ComputeInstance(**{**same, **new}))
    db_session.commit()
    db_session.expire_all()  # a request has a session of its own
    response = http.post("/runner/v1/files/checkpoints/delete", headers=_auth(token), json={"names": ["ckpt-1.pt"]})
    assert response.status_code == 403
    assert [item.key for item in store.list_prefix("projects/")] == [key]


def test_a_box_deletes_from_its_workspace_and_nothing_else(http, machine, store, db_session) -> None:
    """The runner removes what the member deleted on the machine, so a restore doesn't bring it back."""
    job, _, token = machine
    job.kind = ComputeJobKind.BOX
    db_session.flush()
    prefix = f"projects/{job.project_id}/jobs/{job.id}/"
    for key in ("workspace/gone.txt", "workspace/dir/kept.txt", "checkpoints/c.pt", "outputs/o.json", "logs/l.log"):
        store.put(prefix + key, content_type="", size_bytes=1)
    other = "projects/other/jobs/other/workspace/gone.txt"
    store.put(other, content_type="", size_bytes=1)

    def delete(area: str, names, token: str | None = token):
        job.kind = ComputeJobKind.BOX  # a refusal rolls the test's session back
        db_session.flush()
        headers = _auth(token) if token else {}
        return http.post(f"/runner/v1/files/{area}/delete", headers=headers, json={"names": names})

    deleted = delete("workspace", ["gone.txt", "never-stored.txt"])
    refused = [delete(area, ["c.pt"]).status_code for area in ("checkpoints", "outputs", "logs", "inputs")]
    escaping = delete("workspace", ["../c.pt"])
    too_many = delete("workspace", ["x"] * 1001)
    no_token = delete("workspace", ["dir/kept.txt"], token=None)

    assert deleted.json() == {"deleted": 2}
    assert refused == [403, 403, 403, 403]
    assert escaping.status_code == 422 and too_many.status_code == 422 and no_token.status_code == 403
    left = sorted(item.key for item in store.list_prefix("projects/"))
    assert left == sorted(
        [other] + [prefix + k for k in ("workspace/dir/kept.txt", "checkpoints/c.pt", "outputs/o.json", "logs/l.log")]
    )


def test_a_job_cant_delete_stored_files(http, machine, store) -> None:
    job, _, token = machine
    key = f"projects/{job.project_id}/jobs/{job.id}/workspace/x.txt"
    store.put(key, content_type="", size_bytes=1)

    response = http.post("/runner/v1/files/workspace/delete", headers=_auth(token), json={"names": ["x.txt"]})

    assert response.status_code == 403
    assert [item.key for item in store.list_prefix("projects/")] == [key]


def test_inputs_deleted_after_queueing_fail_the_listing(http, machine, store, db_session) -> None:
    job, _, token = machine
    job.input_names = ["gone.tar"]
    db_session.flush()

    response = http.post("/runner/v1/files/inputs/list", headers=_auth(token))

    assert response.status_code == 422 and "gone.tar" in response.json()["error"] + str(response.json()["fields"])


def test_a_job_without_inputs_gets_none(http, machine, store) -> None:
    job, _, token = machine
    store.put(f"projects/{job.project_id}/inputs/a.csv", content_type="", size_bytes=4)
    assert http.post("/runner/v1/start", headers=_auth(token)).json()["inputs"] is False
    assert http.post("/runner/v1/files/inputs/list", headers=_auth(token)).json() == {"files": []}


def test_old_code_folders_no_unfinished_job_uses_are_deleted(machine, store, db_session) -> None:
    from krater.compute import storage_cleanup

    job, _, _ = machine
    job.input_names = ["code/aaaaaaaaaaaaaaaa/"]
    db_session.flush()
    base = f"projects/{job.project_id}/inputs/"
    old, recent = NOW - timedelta(days=10), NOW - timedelta(days=1)
    for name, when in (
        ("code/aaaaaaaaaaaaaaaa/train.py", old),  # the running job's
        ("code/bbbbbbbbbbbbbbbb/train.py", old),  # unused and old: goes
        ("code/bbbbbbbbbbbbbbbb/lib/util.py", old),
        ("code/cccccccccccccccc/train.py", recent),  # unused, but recent
        ("code/dddddddddddddddd/train.py", None),  # no time: kept
        ("data/old.csv", old),  # not code
        ("code/mine/notes.py", old),  # the team's own folder, which happens to be called code
    ):
        store.put(base + name, content_type="", size_bytes=1, modified=when)

    assert storage_cleanup.prune_code_inputs(db_session, store, now=NOW) == 1
    left = sorted(item.key[len(base) :] for item in store.list_prefix(base))
    assert left == [
        "code/aaaaaaaaaaaaaaaa/train.py",
        "code/cccccccccccccccc/train.py",
        "code/dddddddddddddddd/train.py",
        "code/mine/notes.py",
        "data/old.csv",
    ]
