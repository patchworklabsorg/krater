"""Krater's registry endpoint (`/v2/`, `krater.web.routers.image_registry`): a machine's login pulls its job's one image
and nothing else, and only until the runner starts."""

from __future__ import annotations

import base64
import socket
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from krater.compute import image_copy, pull_login, runner_api
from krater.config import Settings, get_settings
from krater.db import get_session
from krater.models import ComputeInstance, ComputeInstanceState, ComputeJobState, ImageCopy
from krater.models.image_import import IMPORT_PENDING, IMPORT_READY
from krater.storage import FakeObjectStore, StorageUnavailableError
from krater.storage.live import S3ObjectStore
from krater.web.app import create_app
from tests.compute.test_scheduler import _submit

INDEX = "sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64
LAYER = "sha256:" + "c" * 64
OTHER = "sha256:" + "d" * 64
INDEX_TYPE = "application/vnd.oci.image.index.v1+json"


@pytest.fixture(autouse=True)
def imports_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.image_registry.get_job_image_store", lambda: store)
    return store


@pytest.fixture
def http(db_session):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: db_session
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
def machine(db_session, member, project, store):
    """A job with a copy, on a machine that is starting: (instance, image copy, its login)."""
    return make_machine(db_session, member, project, store)


def make_machine(db_session, member, project, store, digest=INDEX):
    now = datetime.now(UTC)
    copy = ImageCopy(
        project_id=project.id,
        source_digest=digest,
        source_image="ghcr.io/alice/train:v3",
        state=IMPORT_READY,
        manifests={digest: INDEX_TYPE, CHILD: "application/vnd.oci.image.manifest.v1+json"},
        blobs={LAYER: 123},
        created_at=now,
    )
    db_session.add(copy)
    store.put_bytes(image_copy.blob_key(project.id, digest), b'{"index": 1}')
    job = _submit(db_session, member, project)
    job.image_copy, job.state = copy, ComputeJobState.STARTING
    row = ComputeInstance(
        job_id=job.id,
        attempt=1,
        label=f"krater-{job.id.hex[:12]}-1",
        state=ComputeInstanceState.PROVISIONING,
        provider_offer_id="1",
        gpu_name="RTX 3060",
        interruptible=True,
        gpu_microusd=1,
        disk_microusd=1,
        runner_token_hash=job.id.hex,
    )
    db_session.add(row)
    db_session.flush()
    login = pull_login.issue(row, "krater.example.org", now=now)
    db_session.commit()
    return row, copy, login


def _auth(login, password=None) -> dict[str, str]:
    pair = f"{login.user}:{password or login.password}"
    return {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode()}


def _manifest(copy, digest=INDEX) -> str:
    return f"/v2/images/{copy.id.hex}/manifests/{digest}"


def test_the_login_pulls_its_image(http, machine, project) -> None:
    _, copy, login = machine

    assert http.get("/v2/", headers=_auth(login)).status_code == 200
    got = http.get(_manifest(copy), headers=_auth(login))
    assert (got.status_code, got.content) == (200, b'{"index": 1}')
    assert got.headers["content-type"] == INDEX_TYPE and got.headers["docker-content-digest"] == INDEX
    head = http.head(_manifest(copy), headers=_auth(login))
    assert (head.status_code, head.content, head.headers["content-length"]) == (200, b"", "12")

    blob = f"/v2/images/{copy.id.hex}/blobs/{LAYER}"
    assert http.head(blob, headers=_auth(login)).headers["content-length"] == "123"
    moved = http.get(blob, headers=_auth(login))
    assert moved.status_code == 307
    assert moved.headers["location"] == f"fake://krater-storage/{image_copy.blob_key(project.id, LAYER)}?expires=300"
    assert str(project.id) not in moved.headers["location"]  # the machine's host sees it
    assert moved.headers["cache-control"] == "no-store"


def test_every_other_login_gets_the_same_refusal(http, machine) -> None:
    _, copy, login = machine
    tries = [
        {},
        {"Authorization": "Bearer x"},
        {"Authorization": "Basic !!!"},
        {"Authorization": "Basic " + base64.b64encode(b"no-colon").decode()},
        {"Authorization": "Basic " + "A" * 5000},
        _auth(login, "wrong"),
        {"Authorization": "Basic " + base64.b64encode(f"{'0' * 32}:{login.password}".encode()).decode()},
    ]
    paths = ("/v2/", _manifest(copy))
    answers = {(r.status_code, r.text) for h in tries for r in (http.get(path, headers=h) for path in paths)}
    assert len(answers) == 1 and answers.pop()[0] == 401
    assert http.get("/v2/").headers["www-authenticate"].startswith("Basic ")


def test_a_login_reaches_no_other_image(http, machine, db_session, member, other_project, store) -> None:
    _, mine, login = machine
    _, theirs, _ = make_machine(db_session, member, other_project, store, digest=OTHER)

    paths = {
        _manifest(theirs, OTHER): 403,
        f"/v2/images/{theirs.id.hex}/blobs/{LAYER}": 403,
        _manifest(mine, OTHER): 404,  # their digest under my name
        _manifest(mine, OTHER.replace(":", "-")): 404,  # Docker 29 looks for signatures there, and expects a 404
        f"/v2/images/{mine.id.hex}/referrers/{INDEX}": 404,
        f"/v2/images/{mine.id.hex}/blobs/{OTHER}": 404,
        f"/v2/images/{mine.id.hex}/blobs/{INDEX}": 404,
    }
    for path, status in paths.items():
        assert http.get(path, headers=_auth(login)).status_code == status, path
        assert http.head(path, headers=_auth(login)).status_code == status, path


def _expire(row, copy) -> None:
    row.pull_expires_at = datetime.now(UTC) - timedelta(seconds=1)


def _revoke(row, copy) -> None:
    pull_login.revoke(row)


def _destroying(row, copy) -> None:
    row.destroy_requested_at = datetime.now(UTC)


def _destroyed(row, copy) -> None:
    row.state = ComputeInstanceState.DESTROYED


def _job_ended(row, copy) -> None:
    row.job.state = ComputeJobState.CANCELLED


def _runner_started(row, copy) -> None:
    row.runner_starts = 1


def _copy_again(row, copy) -> None:
    copy.state = IMPORT_PENDING


@pytest.mark.parametrize("ends", [_expire, _revoke, _destroying, _destroyed, _job_ended, _runner_started, _copy_again])
def test_the_login_ends(http, machine, db_session, ends) -> None:
    row, copy, login = machine
    ends(row, copy)
    db_session.commit()
    for path in ("/v2/", _manifest(copy), f"/v2/images/{copy.id.hex}/blobs/{LAYER}"):
        assert http.get(path, headers=_auth(login)).status_code == 401, path


def test_the_runners_start_forgets_the_login(machine, db_session) -> None:
    row, _, _ = machine
    runner_api.start(db_session, row, now=datetime.now(UTC), settings=get_settings())
    assert row.pull_token_hash is None


def test_a_machine_that_runs_but_has_no_runner_yet_can_still_pull(http, machine, db_session) -> None:
    """Lambda says a machine runs once the VM has booted, before the VM pulls the image."""
    row, copy, login = machine
    row.state = ComputeInstanceState.RUNNING
    db_session.commit()
    assert http.get(_manifest(copy), headers=_auth(login)).status_code == 200


def test_with_imports_off_only_the_machines_already_pulling_are_served(http, machine, monkeypatch) -> None:
    _, copy, login = machine
    monkeypatch.setattr(get_settings(), "compute_image_imports", False)
    assert http.get(_manifest(copy), headers=_auth(login)).status_code == 200
    assert http.get("/v2/").status_code == 404
    assert http.get(_manifest(copy), headers=_auth(login, "wrong")).status_code == 404


def test_the_registry_is_read_only(http, machine) -> None:
    _, copy, login = machine
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert http.request(method, _manifest(copy), headers=_auth(login)).status_code == 405


def test_storage_being_down_says_so_without_details(http, machine, store, monkeypatch, db_session) -> None:
    row, copy, login = machine

    def down(key, n):
        raise StorageUnavailableError(f"could not read {key}")

    monkeypatch.setattr(store, "read_prefix", down)
    answer = http.get(_manifest(copy), headers=_auth(login))
    assert answer.status_code == 503 and "images/" not in answer.text
    # The scheduler reads it there: a provider's words, if any, don't say whose fault it was.
    db_session.refresh(row)
    assert row.pull_failed_at is not None and row.pull_served_at is None

    monkeypatch.undo()
    monkeypatch.setattr("krater.web.routers.image_registry.get_job_image_store", lambda: store)
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    assert http.get(_manifest(copy), headers=_auth(login)).status_code == 200
    db_session.refresh(row)
    assert row.pull_served_at > row.pull_failed_at


def test_a_storage_nobody_answers_for_is_kraters_failure_too(http, machine, monkeypatch, db_session) -> None:
    row, copy, login = machine
    with socket.socket() as closed:  # bound and never listening, so nothing else can take the port
        closed.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{closed.getsockname()[1]}"
        settings = Settings(
            s3_mode="live",
            s3_endpoint_url=url,
            s3_public_endpoint_url=url,
            s3_access_key_id="key",
            s3_secret_access_key="secret",
        )
        real = S3ObjectStore(settings)
        monkeypatch.setattr("krater.web.routers.image_registry.get_job_image_store", lambda: real)
        answer = http.get(_manifest(copy), headers=_auth(login))
    assert answer.status_code == 503 and "127.0.0.1" not in answer.text
    db_session.refresh(row)
    assert row.pull_failed_at is not None and row.pull_served_at is None
