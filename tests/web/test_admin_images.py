"""Admin review of container images: /admin/images and its imports, inspecting an image, the inspection page, and the
digest on a job's page."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
    DefinitionBuild,
    DefinitionFile,
    ImageImport,
    ImageInspection,
)
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import FakeRegistry, HistoryStep, ImageDetails, get_registry
from krater.services import compute_jobs
from krater.services.compute_jobs import JobSpec
from krater.weave import StubWeaveClient
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for

IMAGE = "ghcr.io/alice/train:v3"
DIGEST = "sha256:" + "e" * 64
PINNED = f"ghcr.io/alice/train@{DIGEST}"
DETAILS = ImageDetails(
    digest=DIGEST,
    platform_digest=None,
    platform="linux/amd64",
    created="2026-11-01T10:00:00Z",
    size_bytes=3 << 20,
    layers=4,
    entrypoint=["/entrypoint.sh"],
    cmd=["python", "train.py"],
    user="1000",
    env=["HF_HOME=/cache"],
    labels={"org.opencontainers.image.source": "https://github.com/alice/train"},
    history=[HistoryStep(created="2026-11-01T09:30:00Z", created_by="RUN pip install torch", empty_layer=False)],
)


@pytest.fixture
def registry(client) -> FakeRegistry:
    fake = FakeRegistry()
    fake.add(IMAGE, DETAILS)
    client.app.dependency_overrides[get_registry] = lambda: fake
    return fake


@pytest.fixture
def job(login_as, approved_project, db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB))
    job = compute_jobs.submit_job(
        db_session,
        actor_for(member),
        project=project,
        spec=JobSpec(
            name="train",
            image=IMAGE,
            command="python train.py",
            gpu_names=("RTX 3060",),
            target_microusd=70_000,
            max_microusd=100_000,
        ),
        cap_cents=500,
        now=datetime.now(UTC),
        weave_client=StubWeaveClient(),
    )
    job.state = ComputeJobState.RUNNING
    db_session.add(
        ComputeInstance(
            job=job,
            attempt=1,
            label="krtest-img-1",
            state=ComputeInstanceState.RUNNING,
            provider_offer_id="1",
            gpu_name="RTX 3060",
            interruptible=True,
            gpu_microusd=70_000,
            disk_microusd=5_000,
            image_digest=DIGEST,
            image_pinned=True,
        )
    )
    db_session.flush()
    return job


def _inspect(client, image):
    csrf = get_csrf_token(client.get("/admin/images").text)
    return client.post("/admin/images/inspect", data={"csrf_token": csrf, "image": image}, follow_redirects=False)


def test_the_images_page_needs_an_admin(client: TestClient, login_as) -> None:
    assert client.get("/admin/images", follow_redirects=False).status_code == 303
    login_as(REVIEWER_SUB)
    assert client.get("/admin/images").status_code == 403


def test_a_job_on_a_definition_file_has_no_image_to_inspect(client: TestClient, login_as, job, db_session) -> None:
    now = datetime.now(UTC)
    definition = DefinitionFile(
        project_id=job.project_id,
        version=1,
        content="x",
        content_sha256="c" * 64,
        state="approved",
        submitted_by_id=job.submitter_id,
        created_at=now,
    )
    job.definition_build = DefinitionBuild(
        definition=definition, state="failed", expires_at=now, started_by_id=job.submitter_id, created_at=now
    )
    job.image = definition.label
    db_session.flush()
    login_as(ADMIN_SUB)

    page = client.get("/admin/images").text

    assert definition.label not in page and DIGEST not in page


def test_the_images_page_lists_images_and_the_digests_machines_got(client: TestClient, login_as, job) -> None:
    login_as(ADMIN_SUB)

    page = client.get("/admin/images").text

    assert IMAGE in page
    assert DIGEST[:19] in page
    assert "pinned: exactly this ran" in page
    assert f'value="{PINNED}"' in page  # the Inspect button asks for exactly that digest


def test_inspecting_a_digest_stores_and_shows_it(client: TestClient, login_as, job, registry, db_session) -> None:
    login_as(ADMIN_SUB)

    response = _inspect(client, PINNED)

    assert response.status_code == 303
    row = db_session.query(ImageInspection).one()
    assert response.headers["location"] == f"/admin/images/inspections/{row.id}"
    assert registry.calls == [("inspect", PINNED)]
    page = client.get(response.headers["location"]).text
    assert "/entrypoint.sh" in page
    assert "RUN pip install torch" in page
    assert "HF_HOME=/cache" in page
    assert "https://github.com/alice/train" in page
    assert "Pinned: exactly this" in page  # the job that got this digest
    assert f"/compute/{job.id}" in page
    # The images page now links the inspection instead of asking again.
    assert f"/admin/images/inspections/{row.id}" in client.get("/admin/images").text


def test_a_registry_error_comes_back_as_a_message(client: TestClient, login_as, registry, db_session) -> None:
    login_as(ADMIN_SUB)
    registry.fail = "ghcr.io refused Krater (401): the image may be private."

    response = _inspect(client, IMAGE)

    assert response.headers["location"] == "/admin/images"
    assert "the image may be private" in client.get("/admin/images").text
    assert db_session.query(ImageInspection).count() == 0


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_admins_can_inspect(client: TestClient, login_as, registry, sub) -> None:
    login_as(sub)
    csrf = get_csrf_token(client.get("/").text)

    response = client.post("/admin/images/inspect", data={"csrf_token": csrf, "image": IMAGE})

    assert response.status_code == 404
    assert registry.calls == []


def test_the_job_page_shows_the_digest_and_admins_can_inspect_it(client: TestClient, login_as, job) -> None:
    login_as(MEMBER_SUB)
    member_page = client.get(f"/projects/{job.project_id}/compute/{job.id}").text
    assert DIGEST[:19] in member_page
    assert "pinned: exactly this image runs" in member_page
    assert "Inspect this image" not in member_page

    login_as(ADMIN_SUB)
    admin_page = client.get(f"/projects/{job.project_id}/compute/{job.id}").text
    assert "Inspect this image" in admin_page
    assert f'value="{PINNED}"' in admin_page


# -- Imports -------------------------------------------------------------------------------------------------------


@pytest.fixture
def failed_import(job, db_session, monkeypatch) -> ImageImport:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    row = ImageImport(
        project_id=job.project_id,
        source_digest=DIGEST,
        source_image=IMAGE,
        state=IMPORT_FAILED,
        needs_sif=True,
        attempts=5,
        error="<script>alert(1)</script> manifest unknown",
        created_at=datetime(2026, 12, 21, 9, 30, tzinfo=UTC),
        finished_at=datetime(2026, 12, 21, 11, 45, tzinfo=UTC),
    )
    db_session.add(row)
    db_session.flush()
    return row


def _retry(client, row, *, csrf=None):
    csrf = csrf or get_csrf_token(client.get("/admin/images").text)
    return client.post(f"/admin/images/imports/{row.id}/retry", data={"csrf_token": csrf}, follow_redirects=False)


def test_the_images_page_shows_a_failed_import_with_its_error_as_text(client, login_as, failed_import) -> None:
    login_as(ADMIN_SUB)

    page = client.get("/admin/images").text

    assert "&lt;script&gt;alert(1)&lt;/script&gt; manifest unknown" in page
    assert "<script>alert(1)" not in page
    assert DIGEST in page
    assert "2026-12-21 09:30 UTC" in page and "2026-12-21 11:45 UTC" in page
    assert f"/admin/images/imports/{failed_import.id}/retry" in page


def test_a_ready_import_shows_its_sif_and_no_link_to_it(client, login_as, failed_import, db_session) -> None:
    key, sha256 = "images/p/d/s.sif", "5" * 64
    failed_import.state, failed_import.error = IMPORT_READY, None
    failed_import.sif_key, failed_import.sif_sha256, failed_import.sif_bytes = key, sha256, 3 << 30
    db_session.flush()
    login_as(ADMIN_SUB)

    page = client.get("/admin/images").text

    assert sha256 in page and "3.0 GB" in page
    assert key not in page
    assert "Try again" not in page


def test_the_imports_filter(client, login_as, failed_import) -> None:
    login_as(ADMIN_SUB)
    card = f'id="import-{failed_import.id}"'
    assert card in client.get("/admin/images?state=failed").text
    assert card not in client.get("/admin/images?state=ready").text
    assert card in client.get("/admin/images?state=nonsense").text


def test_a_double_click_on_try_again_resets_the_import_once(client, login_as, failed_import, db_session) -> None:
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get("/admin/images").text)

    first = _retry(client, failed_import, csrf=csrf)
    assert first.status_code == 303 and first.headers["location"] == "/admin/images#imports"
    assert "try this import again" in client.get("/admin/images").text
    assert _retry(client, failed_import, csrf=csrf).status_code == 303
    assert "already being tried again" in client.get("/admin/images").text

    db_session.refresh(failed_import)
    assert (failed_import.state, failed_import.attempts) == (IMPORT_PENDING, 0)
    assert db_session.query(AuditEvent).filter_by(action="image_import_retried").count() == 1


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_admins_can_try_an_import_again(client, login_as, failed_import, db_session, sub) -> None:
    login_as(sub)
    csrf = get_csrf_token(client.get("/").text)
    assert _retry(client, failed_import, csrf=csrf).status_code == 403
    db_session.refresh(failed_import)
    assert failed_import.state == IMPORT_FAILED


def test_try_again_asks_weave_and_needs_the_csrf_token(client, login_as, failed_import, db_session, weave_stub) -> None:
    login_as(ADMIN_SUB)
    csrf = get_csrf_token(client.get("/admin/images").text)
    assert _retry(client, failed_import, csrf="wrong").status_code == 403
    weave_stub.set_active(ADMIN_SUB, False)
    assert _retry(client, failed_import, csrf=csrf).status_code == 403
    db_session.refresh(failed_import)
    assert failed_import.state == IMPORT_FAILED
