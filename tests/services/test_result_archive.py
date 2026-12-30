"""The staff-only archive of a completed project's results (`krater.services.result_archive`)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.compute import storage_cleanup
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeEscalation,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    DefinitionBuild,
    DefinitionFile,
    ImageImport,
    ProjectStatus,
    ResultArchive,
    ResultArchiveState,
    ReviewDecision,
    ReviewSource,
)
from krater.models.definition_file import BUILD_FAILED, BUILD_READY
from krater.models.image_import import IMPORT_FAILED, IMPORT_READY
from krater.services import compute_watch, ops_alerts, projects, result_archive, slack_notify
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.slack.fake import FakeSlackClient
from krater.storage import FakeObjectStore, StorageUnavailableError
from tests.factories import approved_project

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
CAP = 1_000_000


@pytest.fixture(autouse=True)
def archive_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "result_archive_enabled", True)


def make_job(db_session, project, member, **fields) -> ComputeJob:
    values = {
        "project_id": project.id,
        "submitter_id": member.user.id,
        "kind": ComputeJobKind.JOB,
        "name": "train",
        "image": "ghcr.io/a/b:1",
        "command": "python t.py",
        "gpu_names": ["RTX 3060"],
        "num_gpus": 1,
        "disk_gb": 32,
        "target_microusd": 50_000,
        "max_microusd": 60_000,
        "interruptible": True,
        "max_wait_minutes": 60,
        "on_max_wait": ComputeEscalation.KEEP_WAITING,
        "max_runtime_minutes": 60,
        "state": ComputeJobState.SUCCEEDED,
        "queued_at": NOW,
    }
    job = ComputeJob(**{**values, **fields})
    db_session.add(job)
    db_session.flush()
    return job


@pytest.fixture
def approved(db_session, weave, reviewer, member):
    return approved_project(db_session, weave, reviewer, member)


@pytest.fixture
def complete(db_session, weave, reviewer, member):
    def _complete(project):
        completion = projects.start_completion(db_session, member, project=project)
        projects.submit_completion(db_session, member, project=project)
        projects.record_review(
            db_session,
            reviewer,
            revision=completion,
            decision=ReviewDecision.APPROVE,
            source=ReviewSource.WEB,
            weave_client=weave,
        )
        db_session.refresh(project)
        assert project.status is ProjectStatus.COMPLETED
        return project

    return _complete


def put(store, project, name: str, content: bytes = b"data", **kwargs) -> str:
    key = f"projects/{project.id}/{name}"
    store.put(key, content_type="", size_bytes=len(content), content=content, **kwargs)
    return key


def names(store, prefix: str) -> list[str]:
    return [item.key[len(prefix) :] for item in store.list_prefix(prefix)]


def run(db_session, store, project, *, cap=CAP, **kwargs):
    return result_archive.run_due(db_session, store, now=project.files_delete_on, cap_bytes=cap, **kwargs)


def test_results_are_moved_and_the_rest_is_deleted_without_any_run_being_marked(
    db_session, member, approved, complete
) -> None:
    good = make_job(db_session, approved, member, input_names=["code/abc/", "data/"])
    stopped = make_job(db_session, approved, member, state=ComputeJobState.CANCELLED)
    smoke = make_job(db_session, approved, member, smoke_minutes=5)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{good.id}/outputs/model.pt", b"weights")
    put(store, project, f"jobs/{good.id}/logs/attempt-1.log", b"log")
    put(store, project, f"jobs/{stopped.id}/checkpoints/latest.pt", b"ckpt")
    put(store, project, f"jobs/{smoke.id}/outputs/x", b"smoke")
    put(store, project, "inputs/code/abc/train.py", b"print()")
    put(store, project, "inputs/code/old/train.py", b"old")
    put(store, project, "inputs/data/set.bin", b"dataset")
    put(store, project, "workspaces/w/home.txt", b"private")

    assert run(db_session, store, project) == (1, [])

    target = result_archive.archive_prefix(project.id)
    assert names(store, target) == sorted(
        [
            "inputs/code/abc/train.py",
            f"jobs/{good.id}/logs/attempt-1.log",
            f"jobs/{good.id}/outputs/model.pt",
            f"jobs/{stopped.id}/checkpoints/latest.pt",
            "manifest.json",
        ]
    )
    manifest = json.loads(store.read_prefix(target + "manifest.json", CAP))
    model = next(f for f in manifest["files"] if f["name"].endswith("model.pt"))
    assert model["sha256"] == hashlib.sha256(b"weights").hexdigest()
    assert {job["final_run"] for job in manifest["jobs"]} == {False}

    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == [project.id]
    assert store.list_prefix(f"projects/{project.id}/") == []
    assert len(names(store, target)) == 5


@pytest.mark.parametrize("deleted", [False, True])
def test_the_manifest_names_the_sif_that_a_job_ran(db_session, member, approved, complete, deleted) -> None:
    sif = ImageImport(
        project_id=approved.id,
        source_digest="sha256:" + "a" * 64,
        source_image="ghcr.io/a/b:1",
        state=IMPORT_READY,
        needs_sif=True,
        sif_key="images/x.sif",
        sif_sha256="b" * 64,
        sif_bytes=4,
        created_at=NOW,
    )
    built = DefinitionBuild(
        definition=DefinitionFile(
            project_id=approved.id,
            version=1,
            content="x",
            content_sha256="c" * 64,
            state="approved",
            submitted_by_id=member.user.id,
            created_at=NOW,
        ),
        state=BUILD_READY,
        sif_key="images/y.sif",
        sif_sha256="d" * 64,
        sif_bytes=4,
        expires_at=NOW,
        started_by_id=member.user.id,
        created_at=NOW,
    )
    if deleted:  # `image_cleanup` took the files
        sif.state, sif.sif_key, built.state, built.sif_key = IMPORT_FAILED, None, BUILD_FAILED, None
    db_session.add_all([sif, built])
    db_session.flush()
    on_definition = make_job(db_session, approved, member, definition_build_id=built.id)
    on_sif = make_job(db_session, approved, member, image_import_id=sif.id)
    on_image = make_job(db_session, approved, member)
    # Krater built or signed the SIF again after this one ran: its machine's own record counts.
    earlier = make_job(db_session, approved, member, image_import_id=sif.id)
    db_session.add(
        ComputeInstance(job=earlier, attempt=1, label="krtest-1", state=ComputeInstanceState.DESTROYED,
                        provider_offer_id="1", gpu_name="RTX 3060", interruptible=True, gpu_microusd=1, disk_microusd=1,
                        sif_sha256="e" * 64)
    )  # fmt: skip
    built.unsigned_sha256, built.sif_sha256 = built.sif_sha256, "f" * 64
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{on_sif.id}/outputs/model.pt")

    assert run(db_session, store, project) == (1, [])

    manifest = json.loads(store.read_prefix(result_archive.archive_prefix(project.id) + "manifest.json", CAP))
    assert {job["id"]: job["sif_sha256"] for job in manifest["jobs"]} == {
        str(on_sif.id): "b" * 64,
        str(on_definition.id): "d" * 64,
        str(on_image.id): None,
        str(earlier.id): "e" * 64,
    }


def test_the_manifest_doesnt_name_an_import_that_was_signed_after_an_old_job(
    db_session, member, approved, complete
) -> None:
    """Krater noted no SIF for a job from before signing, and built the import again since."""
    sif = ImageImport(project_id=approved.id, source_digest="sha256:" + "a" * 64, source_image="ghcr.io/a/b:1",
                      state=IMPORT_READY, needs_sif=True, sif_key="images/x.sif", sif_sha256="b" * 64, sif_bytes=4,
                      signing_key="c" * 64, signed_sha256="b" * 64, created_at=NOW)  # fmt: skip
    db_session.add(sif)
    db_session.flush()
    job = make_job(db_session, approved, member, image_import_id=sif.id)
    project, store = complete(approved), FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/model.pt")

    assert run(db_session, store, project) == (1, [])

    manifest = json.loads(store.read_prefix(result_archive.archive_prefix(project.id) + "manifest.json", CAP))
    assert manifest["jobs"][0]["sif_sha256"] is None


def test_nothing_moves_or_is_deleted_before_the_archive_is_done(db_session, member, approved, complete) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a")

    early = project.files_delete_on - timedelta(minutes=1)
    assert result_archive.run_due(db_session, store, now=early, cap_bytes=CAP) == (0, [])
    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == []
    assert names(store, f"projects/{project.id}/") == [f"jobs/{job.id}/outputs/a"]


def test_a_storage_error_loses_nothing_and_the_next_run_goes_on(
    db_session, member, approved, complete, monkeypatch
) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a", b"a")
    bad = put(store, project, f"jobs/{job.id}/outputs/b", b"b")
    db_session.commit()
    real = store.open_stream

    def flaky(key):
        if key == bad:
            raise StorageUnavailableError("down")
        return real(key)

    monkeypatch.setattr(store, "open_stream", flaky)
    done, failed = run(db_session, store, project)
    assert done == 0 and len(failed) == 1
    archive = result_archive.for_project(db_session, project)
    assert archive.state is ResultArchiveState.PENDING and "down" in archive.last_error
    assert store.head(bad) is not None
    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == []

    monkeypatch.setattr(store, "open_stream", real)
    assert run(db_session, store, project) == (1, [])
    assert len(names(store, result_archive.archive_prefix(project.id))) == 3
    assert archive.last_error is None


def test_a_short_copy_keeps_the_original(db_session, member, approved, complete, monkeypatch) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    key = put(store, project, f"jobs/{job.id}/outputs/a", b"whole")
    db_session.commit()
    monkeypatch.setattr(store, "put_stream", lambda target, body, size_bytes: store.put_bytes(target, body.read()[:2]))

    done, failed = run(db_session, store, project)

    assert done == 0 and "not complete" in failed[0]
    assert store.head(key) is not None


def test_a_run_stops_between_files_and_the_next_one_finishes(db_session, member, approved, complete) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    for name in "abc":
        put(store, project, f"jobs/{job.id}/outputs/{name}")
    asked = iter([False, False, True])

    assert run(db_session, store, project, stop=lambda: next(asked)) == (0, [])
    assert len(names(store, f"projects/{project.id}/")) == 2
    assert run(db_session, store, project) == (1, [])
    assert names(store, f"projects/{project.id}/") == []


def test_over_the_cap_everything_waits_for_an_admin(db_session, member, admin, approved, complete) -> None:
    final, other = make_job(db_session, approved, member), make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{final.id}/outputs/a", b"12345")
    put(store, project, f"jobs/{other.id}/outputs/b", b"12345")

    assert run(db_session, store, project, cap=9) == (0, [])
    archive = result_archive.for_project(db_session, project)
    assert archive.state is ResultArchiveState.NEEDS_DECISION and archive.measured_bytes == 10
    assert "1 project has more" in ops_alerts._result_archive_waiting(db_session)
    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == []
    assert len(names(store, f"projects/{project.id}/")) == 2

    with pytest.raises(NotAllowed):
        result_archive.decide(db_session, member, archive=archive, final_only=False, reason="mine")
    with pytest.raises(ValidationFailed):
        result_archive.decide(db_session, admin, archive=archive, final_only=False, reason=" ")
    with pytest.raises(InvalidState, match="No run is marked"):
        result_archive.decide(db_session, admin, archive=archive, final_only=True, reason="space")
    result_archive.mark_final(db_session, member, job=final, now=NOW)
    result_archive.decide(db_session, admin, archive=archive, final_only=True, reason="space")

    # The marks now say what is deleted, so nobody can change them.
    with pytest.raises(InvalidState):
        result_archive.unmark_final(db_session, member, job=final, now=NOW)
    with pytest.raises(InvalidState):
        result_archive.mark_final(db_session, member, job=other, now=NOW)

    assert run(db_session, store, project, cap=9) == (1, [])
    kept = names(store, result_archive.archive_prefix(project.id))
    assert kept == [f"jobs/{final.id}/outputs/a", "manifest.json"]


def test_only_completed_projects_with_real_runs_are_archived(
    db_session, member, approved, complete, monkeypatch
) -> None:
    make_job(db_session, approved, member, smoke_minutes=5)
    make_job(db_session, approved, member, kind=ComputeJobKind.BOX, command=None)
    complete(approved)
    assert db_session.scalars(sa.select(ResultArchive)).all() == []


def test_a_withdrawn_project_is_not_archived(db_session, member, approved) -> None:
    job = make_job(db_session, approved, member)
    projects.withdraw(db_session, member, project=approved, reason="done")
    store = FakeObjectStore()
    put(store, approved, f"jobs/{job.id}/outputs/a")

    assert result_archive.for_project(db_session, approved) is None
    assert compute_watch.delete_due_files(db_session, store, store, now=approved.files_delete_on) == [approved.id]
    assert names(store, "") == []


def test_with_the_archive_off_nothing_changes(db_session, member, approved, complete, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "result_archive_enabled", False)
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a")

    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == [project.id]
    assert names(store, "") == []


def test_only_admins_read_it_and_a_download_is_recorded(
    db_session, member, reviewer, admin, approved, complete
) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a")
    run(db_session, store, project)
    archive = result_archive.for_project(db_session, project)
    row, manifest = result_archive.list_files(db_session, admin, archive)
    assert manifest.name == "manifest.json"

    for actor in (member, reviewer):
        with pytest.raises(NotAllowed):
            result_archive.list_archives(db_session, actor)
        with pytest.raises(NotAllowed):
            result_archive.get_archive(db_session, actor, archive.id)
        with pytest.raises(NotAllowed):
            result_archive.download_url(db_session, store, actor, archive=archive, file_id=row.id)
        with pytest.raises(NotAllowed):
            result_archive.remove(db_session, actor, archive=archive, reason="x", now=NOW)

    url = result_archive.download_url(db_session, store, admin, archive=archive, file_id=row.id)
    assert f"archive/{project.id}/jobs/{job.id}/outputs/a" in url
    event = db_session.scalar(sa.select(AuditEvent).where(AuditEvent.action == result_archive.AUDIT_DOWNLOADED))
    assert event.actor_id == admin.user.id and event.payload == {"name": row.name}
    with pytest.raises(NotFound):
        result_archive.download_url(db_session, store, admin, archive=archive, file_id=archive.id)


def test_an_admin_removes_an_archive(db_session, member, admin, approved, complete) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a")
    run(db_session, store, project)
    archive = result_archive.for_project(db_session, project)

    result_archive.remove(db_session, admin, archive=archive, reason="the team asked", now=NOW)
    assert not result_archive.is_kept(db_session, project)
    store.create_multipart_upload(f"archive/{project.id}/half")

    assert result_archive.purge_removed(db_session, store) == (2, [])
    assert store.multipart_uploads == {}
    assert names(store, "archive/") == []
    assert result_archive.list_files(db_session, admin, archive) == []
    assert archive.state is ResultArchiveState.REMOVED
    with pytest.raises(InvalidState):
        result_archive.remove(db_session, admin, archive=archive, reason="again", now=NOW)


def test_removing_before_the_date_lets_the_files_be_deleted(db_session, member, admin, approved, complete) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a")
    archive = result_archive.for_project(db_session, project)
    result_archive.remove(db_session, admin, archive=archive, reason="the team asked", now=NOW)

    assert run(db_session, store, project) == (0, [])
    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == [project.id]
    assert names(store, "") == []


def test_marking_a_final_run(db_session, member, make_actor, reviewer, approved) -> None:
    job = make_job(db_session, approved, member)
    running = make_job(db_session, approved, member, state=ComputeJobState.RUNNING)
    assert result_archive.needs_final_run(db_session, approved)

    with pytest.raises(NotAllowed):
        result_archive.mark_final(db_session, reviewer, job=job, now=NOW)
    with pytest.raises(InvalidState):
        result_archive.mark_final(db_session, member, job=running, now=NOW)
    result_archive.mark_final(db_session, member, job=job, now=NOW)
    assert job.final_run_at == NOW and not result_archive.needs_final_run(db_session, approved)
    result_archive.unmark_final(db_session, member, job=job, now=NOW)
    assert result_archive.needs_final_run(db_session, approved)


def test_the_team_is_reminded_on_submitting_and_on_finishing(
    db_session, member, weave, reviewer, approved, complete
) -> None:
    job = make_job(db_session, approved, member)
    slack = FakeSlackClient()
    completion = projects.start_completion(db_session, member, project=approved)
    projects.submit_completion(db_session, member, project=approved)
    assert result_archive.projects_to_remind(db_session) == [approved]

    slack_notify.notify_revision_submitted(db_session, slack, weave, revision=completion, feed_channel_id=None)
    slack_notify.notify_revision_submitted(db_session, slack, weave, revision=completion, feed_channel_id=None)
    texts = [message["text"] for message in slack.messages.values()]
    assert texts.count(result_archive.REMINDER) == 1

    projects.record_review(
        db_session,
        reviewer,
        revision=completion,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    before = set(slack.messages)
    slack_notify.announce_archive(db_session, slack, project=approved)
    notice = next(message["text"] for key, message in slack.messages.items() if key not in before)
    assert result_archive.TEAM_NOTICE in notice and result_archive.REMINDER in notice
    assert "keeps no copy" not in notice

    result_archive.mark_final(db_session, member, job=job, now=NOW)
    assert result_archive.projects_to_remind(db_session) == []


def test_the_code_a_real_run_used_outlives_the_code_cleanup(db_session, member, approved, monkeypatch) -> None:
    long_ago = NOW - timedelta(days=90)
    ran, smoke = "a" * 16, "b" * 16
    make_job(db_session, approved, member, input_names=[f"code/{ran}/"], queued_at=long_ago)
    make_job(db_session, approved, member, input_names=[f"code/{smoke}/"], smoke_minutes=5)
    store = FakeObjectStore()
    for folder in (ran, smoke):
        put(store, approved, f"inputs/code/{folder}/t.py", modified=long_ago)

    storage_cleanup.prune_code_inputs(db_session, store, now=NOW)
    assert names(store, f"projects/{approved.id}/inputs/code/") == [f"{ran}/t.py"]


def test_keeping_only_final_runs_never_archives_nothing(db_session, member, admin, approved, complete) -> None:
    job = make_job(db_session, approved, member, final_run_at=NOW)
    other = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{job.id}/outputs/a", b"12345")
    run(db_session, store, project, cap=1)
    archive = result_archive.for_project(db_session, project)
    result_archive.decide(db_session, admin, archive=archive, final_only=True, reason="space")
    # Its files are gone since; another run's are still there.
    store.delete(f"projects/{project.id}/jobs/{job.id}/outputs/a")
    put(store, project, f"jobs/{other.id}/outputs/b", b"12345")

    assert run(db_session, store, project, cap=1) == (0, [])
    assert archive.state is ResultArchiveState.NEEDS_DECISION
    assert compute_watch.delete_due_files(db_session, store, store, now=project.files_delete_on) == []


def test_the_checkpoints_that_a_kept_run_started_from_are_kept_with_it(
    db_session, member, admin, approved, complete
) -> None:
    """The run stored only what it wrote itself. The others here are no results: a smoke test, and an unmarked run."""
    smoke = make_job(db_session, approved, member, smoke_minutes=5)
    unmarked = make_job(db_session, approved, member, checkpoint_sources=[str(smoke.id)])
    sources = [str(unmarked.id), str(smoke.id)]
    final = make_job(db_session, approved, member, final_run_at=NOW, checkpoint_sources=sources)
    project = complete(approved)
    store = FakeObjectStore()
    put(store, project, f"jobs/{smoke.id}/checkpoints/frozen.pt", b"1")
    put(store, project, f"jobs/{smoke.id}/outputs/x", b"2")
    put(store, project, f"jobs/{unmarked.id}/checkpoints/last.pt", b"3")
    put(store, project, f"jobs/{unmarked.id}/outputs/x", b"4")
    put(store, project, f"jobs/{final.id}/checkpoints/last.pt", b"5")
    run(db_session, store, project, cap=1)
    archive = result_archive.for_project(db_session, project)
    result_archive.decide(db_session, admin, archive=archive, final_only=True, reason="space")

    assert run(db_session, store, project) == (1, [])

    target = result_archive.archive_prefix(project.id)
    kept = [
        f"jobs/{job.id}/checkpoints/{name}.pt" for job, name in ((smoke, "frozen"), (unmarked, "last"), (final, "last"))
    ]
    assert names(store, target) == sorted([*kept, "manifest.json"])
    manifest = json.loads(store.read_prefix(target + "manifest.json", CAP))
    assert [job["checkpoint_sources"] for job in manifest["jobs"]] == [sources]


def test_switching_it_off_keeps_the_code_already_promised(db_session, member, approved, complete, monkeypatch) -> None:
    long_ago = NOW - timedelta(days=90)
    make_job(db_session, approved, member, input_names=["code/aaaaaaaaaaaaaaaa/t.py"], queued_at=long_ago)
    project = complete(approved)
    monkeypatch.setattr(get_settings(), "result_archive_enabled", False)
    store = FakeObjectStore()
    put(store, project, "inputs/code/aaaaaaaaaaaaaaaa/t.py", modified=long_ago)

    assert storage_cleanup.prune_code_inputs(db_session, store, now=NOW) == 0
    assert run(db_session, store, project) == (1, [])
    assert "inputs/code/aaaaaaaaaaaaaaaa/t.py" in names(store, result_archive.archive_prefix(project.id))


def test_an_original_that_changed_after_its_copy_is_copied_again(
    db_session, member, approved, complete, monkeypatch
) -> None:
    job = make_job(db_session, approved, member)
    project = complete(approved)
    store = FakeObjectStore()
    name = f"jobs/{job.id}/outputs/a"
    put(store, project, name, b"old")
    db_session.commit()
    real = store.delete

    def refuse(key):
        raise StorageUnavailableError("down")

    monkeypatch.setattr(store, "delete", refuse)
    assert run(db_session, store, project)[0] == 0
    monkeypatch.setattr(store, "delete", real)
    put(store, project, name, b"newer")

    assert run(db_session, store, project) == (1, [])
    assert store.read_prefix(result_archive.archive_prefix(project.id) + name, 9) == b"newer"


def test_nobody_is_told_results_are_kept_when_they_are_not(db_session, member, approved, complete, monkeypatch) -> None:
    make_job(db_session, approved, member)
    monkeypatch.setattr(get_settings(), "result_archive_enabled", False)
    project = complete(approved)
    monkeypatch.setattr(get_settings(), "result_archive_enabled", True)
    assert not result_archive.is_kept(db_session, project)
    assert result_archive.projects_to_remind(db_session) == []


def test_a_failing_purge_is_reported_and_does_not_raise(
    db_session, member, admin, approved, complete, monkeypatch
) -> None:
    make_job(db_session, approved, member)
    project = complete(approved)
    archive = result_archive.for_project(db_session, project)
    result_archive.remove(db_session, admin, archive=archive, reason="asked", now=NOW)
    store = FakeObjectStore()

    def down(prefix):
        raise StorageUnavailableError("down")

    monkeypatch.setattr(store, "list_prefix", down)
    gone, failed = result_archive.purge_removed(db_session, store)
    assert gone == 0 and "down" in failed[0]


@pytest.mark.parametrize(
    ("name", "folder"),
    [
        ("code/abc/", "code/abc/"),
        ("code/abc/src/t.py", "code/abc/"),
        ("code/", "code/"),
        ("code/t.py", "code/t.py"),
        ("data/code/", None),
    ],
)
def test_code_folder(name, folder) -> None:
    assert result_archive.code_folder(name) == folder


def test_a_mark_does_not_wait_for_the_worker(db_session, member, approved, complete, monkeypatch) -> None:
    job = make_job(db_session, approved, member)
    complete(approved)
    asked = []
    monkeypatch.setattr(result_archive, "_lock_now", lambda session, archive: asked.append(archive))
    result_archive.mark_final(db_session, member, job=job, now=NOW)
    assert len(asked) == 1
