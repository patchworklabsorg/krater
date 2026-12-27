"""What the worker watches for admins (`krater.services.compute_watch`): storage use by project, the provider's credit,
deleting a finished project's files on its date, and the alerts and channel notices that go with them."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute.image_import import project_prefix
from krater.config import Settings, get_settings
from krater.models import (
    AuditEvent,
    ComputeEscalation,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeSettings,
    DefinitionBuild,
    DefinitionFile,
    ImageCopy,
    ImageImport,
    StorageUsage,
)
from krater.models.image_import import IMPORT_READY
from krater.services import compute_halt, compute_watch, ops_alerts, projects, slack_notify
from krater.services.actor import Actor
from krater.services.compute_jobs import AUDIT_JOB_ENDED, AUDIT_JOB_IDLE
from krater.slack.fake import FakeSlackClient
from krater.storage import FakeObjectStore, StorageUnavailableError
from tests.factories import new_project

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
CHANNEL = "C_ALERTS"


def _put(store: FakeObjectStore, key: str, size: int) -> None:
    store.put(key, content_type="application/octet-stream", size_bytes=size)


def _job(db_session: Session, project, member: Actor) -> ComputeJob:
    job = ComputeJob(
        project_id=project.id,
        submitter_id=member.user.id,
        kind=ComputeJobKind.JOB,
        name="train",
        image="ghcr.io/a/b:1",
        command="python t.py",
        gpu_names=["RTX 3060"],
        num_gpus=1,
        disk_gb=32,
        target_microusd=50_000,
        max_microusd=60_000,
        interruptible=True,
        max_wait_minutes=60,
        on_max_wait=ComputeEscalation.KEEP_WAITING,
        max_runtime_minutes=60,
        state=ComputeJobState.SUCCEEDED,
        queued_at=NOW,
    )
    db_session.add(job)
    db_session.flush()
    return job


def _settings_row(db_session: Session) -> ComputeSettings:
    compute_halt.current(db_session)
    return db_session.get(ComputeSettings, 1)


# -- Storage use ---------------------------------------------------------------------------------------------------


def test_storage_is_counted_by_project_with_images_apart(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover")
    compute, images = FakeObjectStore(), FakeObjectStore()
    _put(compute, f"projects/{project.id}/jobs/{uuid.uuid4()}/checkpoints/a.ckpt", 300)
    _put(compute, f"projects/{project.id}/jobs/{uuid.uuid4()}/outputs/b.txt", 200)
    _put(compute, f"projects/{uuid.uuid4()}/jobs/x/outputs/gone.txt", 7)  # a project Krater doesn't know
    _put(images, "revisions/r/screenshot.png", 40)

    total = compute_watch.record_storage(db_session, compute, images, now=NOW)

    assert total == 547
    assert compute_watch.storage_by_project(db_session) == {project.id: 500}
    assert compute_watch.storage_totals(db_session) == (547, 40, NOW)

    job_images = FakeObjectStore()
    _put(job_images, "images/p/blobs/x", 60)
    # A bucket of its own for job images shares the store, so it counts towards how full that is.
    compute_watch.record_storage(db_session, compute, images, job_images, now=NOW)
    assert compute_watch.storage_totals(db_session) == (607, 40, NOW)

    compute_watch.record_storage(db_session, FakeObjectStore(), None, now=NOW + timedelta(hours=1))
    assert db_session.scalars(sa.select(StorageUsage)).all() == []  # replaced, not added to


def test_job_images_on_a_service_of_their_own_count_but_not_towards_the_main_store(
    db_session: Session, member: Actor, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_s3_endpoint_url", "https://images.example.org")
    project = new_project(db_session, member, title="Rover")
    compute, job_images = FakeObjectStore(), FakeObjectStore()
    _put(compute, f"projects/{project.id}/jobs/x/outputs/a", 300)
    _put(job_images, f"{project_prefix(project.id)}blobs/x", 60)
    _put(job_images, "images/privacy-check", 5)

    def count(at: datetime) -> int:
        return compute_watch.record_storage(db_session, compute, None, job_images, job_images_apart=True, now=at)

    assert count(NOW) == 300
    assert compute_watch.job_images_by_project(db_session) == {project.id: 60}
    assert compute_watch.storage_totals(db_session) == (300, 0, NOW)

    def down(prefix: str) -> list:
        raise StorageUnavailableError("no answer")

    # Only the main store answers: it is counted, and the images keep their last count.
    job_images.list_prefix = down
    _put(compute, f"projects/{project.id}/jobs/x/outputs/b", 100)
    assert count(NOW + timedelta(hours=1)) == 400
    assert compute_watch.storage_by_project(db_session) == {project.id: 460}


# -- Finished projects' files --------------------------------------------------------------------------------------


def _withdrawn(db_session: Session, member: Actor):
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    projects.submit(db_session, member, project=project, criteria_read=True)
    projects.withdraw(db_session, member, project=project, reason="done")
    return project


def test_finishing_a_project_fixes_its_file_deletion_date(db_session: Session, member: Actor) -> None:
    project = _withdrawn(db_session, member)

    assert project.files_delete_on == project.finished_at + timedelta(days=30)


def test_with_the_setting_at_zero_files_are_kept(db_session: Session, member: Actor) -> None:
    _settings_row(db_session).finished_files_days = 0
    project = _withdrawn(db_session, member)

    assert project.files_delete_on is None


def test_files_are_deleted_on_the_date_and_not_before(db_session: Session, member: Actor) -> None:
    project = _withdrawn(db_session, member)
    other = new_project(db_session, member, title="Still going")
    store = FakeObjectStore()
    _put(store, f"projects/{project.id}/jobs/j/outputs/a.txt", 10)
    _put(store, f"projects/{project.id}/jobs/j/checkpoints/b.ckpt", 20)
    _put(store, f"projects/{other.id}/jobs/k/outputs/keep.txt", 5)
    due = project.files_delete_on

    assert compute_watch.delete_due_files(db_session, store, store, now=due - timedelta(minutes=1)) == []
    assert len(store.list_prefix(f"projects/{project.id}/")) == 2

    assert compute_watch.delete_due_files(db_session, store, store, now=due) == [project.id]
    assert store.list_prefix(f"projects/{project.id}/") == []
    assert len(store.list_prefix(f"projects/{other.id}/")) == 1
    assert project.files_deleted_at == due
    (event,) = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == compute_watch.AUDIT_FILES_DELETED))
    assert event.payload["objects"] == 2 and event.payload["bytes"] == 30

    # Once only.
    assert compute_watch.delete_due_files(db_session, store, store, now=due + timedelta(days=1)) == []


def test_a_project_that_finished_before_dates_existed_is_never_deleted(db_session: Session, member: Actor) -> None:
    project = _withdrawn(db_session, member)
    project.files_delete_on = None
    db_session.flush()
    store = FakeObjectStore()
    _put(store, f"projects/{project.id}/jobs/j/outputs/a.txt", 10)

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW + timedelta(days=3650)) == []
    assert len(store.list_prefix(f"projects/{project.id}/")) == 1


def test_the_finish_notice_gives_the_file_deletion_date_when_the_project_ran_compute(
    db_session: Session, member: Actor
) -> None:
    project = _withdrawn(db_session, member)
    _job(db_session, project, member)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover")

    slack_notify.announce_archive(db_session, slack_client, project=project)

    (message,) = slack_client.messages.values()
    due = project.files_delete_on
    assert f"deletes the project's checkpoints and outputs on {due:%B} {due.day}, {due:%Y}" in message["text"]
    assert "krater download" in message["text"]
    assert "images it built" not in message["text"]


@pytest.mark.parametrize("model", [ImageImport, ImageCopy, DefinitionBuild])
def test_the_finish_notice_says_the_built_images_go_too(db_session: Session, member: Actor, model) -> None:
    project = _withdrawn(db_session, member)
    _job(db_session, project, member)
    if model is DefinitionBuild:
        definition = DefinitionFile(
            project_id=project.id,
            version=1,
            content="x",
            content_sha256="c" * 64,
            state="approved",
            submitted_by_id=member.user.id,
            created_at=NOW,
        )
        row = DefinitionBuild(
            definition=definition, state="failed", expires_at=NOW, started_by_id=member.user.id, created_at=NOW
        )
    else:
        row = model(
            project_id=project.id,
            source_digest="sha256:" + "d" * 64,
            source_image="ghcr.io/a/b:1",
            state=IMPORT_READY,
            created_at=NOW,
        )
    db_session.add(row)
    db_session.flush()
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover")

    slack_notify.announce_archive(db_session, slack_client, project=project)

    (message,) = slack_client.messages.values()
    assert "The images it built for the project's jobs go too." in message["text"]


def test_the_finish_notice_says_nothing_about_files_without_compute(db_session: Session, member: Actor) -> None:
    project = _withdrawn(db_session, member)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover")

    slack_notify.announce_archive(db_session, slack_client, project=project)

    (message,) = slack_client.messages.values()
    assert "checkpoints" not in message["text"]


# -- Alerts --------------------------------------------------------------------------------------------------------


def _watch(db_session: Session, slack: FakeSlackClient, now: datetime, settings: Settings | None = None) -> list[str]:
    ops_alerts.check(db_session, settings or Settings(), now=now)
    return ops_alerts.deliver(db_session, slack, CHANNEL, now=now)


def _last(slack: FakeSlackClient) -> str:
    """The alerts channel's newest message that isn't about GPU prices (the tests don't refresh them)."""
    ordered = sorted(slack.messages.items(), key=lambda kv: kv[0][1])
    texts = [m["text"] for (channel, _), m in ordered if channel == CHANNEL and "GPU prices" not in m["text"]]
    return texts[-1]


def test_stopping_compute_opens_an_alert_until_it_is_back_on(db_session: Session, admin: Actor) -> None:
    slack = FakeSlackClient()
    compute_halt.pause(db_session, admin, reason="Vast is billing oddly", now=NOW)

    assert "compute_halted" in _watch(db_session, slack, NOW)
    assert "Vast is billing oddly" in _last(slack)

    compute_halt.resume(db_session, admin, reason="fixed", now=NOW + timedelta(minutes=10))
    assert "compute_halted" in _watch(db_session, slack, NOW + timedelta(minutes=10))
    assert "cleared" in _last(slack)


def test_unknown_charges_alert_for_a_day(db_session: Session) -> None:
    slack = FakeSlackClient()
    db_session.add(
        AuditEvent(action=ops_alerts.AUDIT_UNKNOWN_CHARGES, payload={"sources": ["instance-77"]}, created_at=NOW)
    )
    db_session.flush()

    assert "unknown_charges" in _watch(db_session, slack, NOW + timedelta(hours=1))
    assert "instance-77" in _last(slack)
    assert "unknown_charges" in _watch(db_session, slack, NOW + timedelta(hours=25))
    assert "cleared" in _last(slack)


def test_old_unknown_charges_dont_alert(db_session: Session) -> None:
    db_session.add(
        AuditEvent(
            action=ops_alerts.AUDIT_UNKNOWN_CHARGES,
            payload={"sources": ["instance-1"]},
            created_at=NOW - timedelta(days=3),
        )
    )
    db_session.flush()

    assert "unknown_charges" not in _watch(db_session, FakeSlackClient(), NOW)


def test_low_credit_alerts_only_once_a_threshold_is_set(db_session: Session) -> None:
    slack = FakeSlackClient()
    compute_watch.record_credit(db_session, "vast", Decimal("12.50"), now=NOW)
    assert "low_credit" not in _watch(db_session, slack, NOW)

    _settings_row(db_session).credit_alert_cents = 5000
    assert "low_credit" in _watch(db_session, slack, NOW + timedelta(minutes=5))
    assert "$12.50 left" in _last(slack)

    compute_watch.record_credit(db_session, "vast", Decimal("80"), now=NOW + timedelta(hours=1))
    assert "low_credit" in _watch(db_session, slack, NOW + timedelta(hours=1))
    assert "cleared" in _last(slack)


def test_running_out_of_credit_alerts_without_a_threshold_and_only_once(db_session: Session) -> None:
    slack = FakeSlackClient()
    _settings_row(db_session).credit_alert_cents = 5000  # a low credit alert too: only the "out" one opens
    compute_watch.record_credit(db_session, "vast", Decimal("0"), now=NOW)

    opened = _watch(db_session, slack, NOW)

    assert "credit_out" in opened and "low_credit" not in opened
    assert "Vast has stopped every machine" in _last(slack) and "Add credit on Vast" in _last(slack)

    compute_watch.record_credit(db_session, "vast", Decimal("80"), now=NOW + timedelta(minutes=5))
    assert "credit_out" in _watch(db_session, slack, NOW + timedelta(minutes=5))
    assert "cleared" in _last(slack)


def test_no_credit_alert_while_there_is_credit_and_no_threshold(db_session: Session) -> None:
    compute_watch.record_credit(db_session, "vast", Decimal("0.01"), now=NOW)

    assert "credit_out" not in _watch(db_session, FakeSlackClient(), NOW)


def test_a_missing_credit_reading_keeps_the_last_one(db_session: Session) -> None:
    compute_watch.record_credit(db_session, "vast", Decimal("40"), now=NOW)
    compute_watch.record_credit(db_session, "vast", None, now=NOW + timedelta(hours=1))

    latest = compute_watch.latest_credit(db_session)
    assert (latest.credit_microusd, latest.observed_at) == (40_000_000, NOW)


def test_storage_nearly_full_alerts_when_the_capacity_is_known(db_session: Session) -> None:
    slack = FakeSlackClient()
    store = FakeObjectStore()
    _put(store, "projects/x/a", 900)
    compute_watch.record_storage(db_session, store, None, now=NOW)

    assert "store_full" not in _watch(db_session, slack, NOW)  # capacity unknown
    tiny = Settings(compute_store_capacity_gb=1)
    db_session.execute(sa.update(StorageUsage).values(bytes=int(0.85 * 1024**3)))
    assert "store_full" in _watch(db_session, slack, NOW, tiny)
    assert "of 1 GB" in _last(slack)


class _FullStore(FakeObjectStore):
    """SeaweedFS without a writable volume: it lists, reads and deletes, and takes an empty object, but no bytes."""

    full = True

    def put_bytes(self, key: str, content: bytes, *, content_type: str = "application/octet-stream") -> None:
        if self.full and content:
            raise StorageUnavailableError(f"could not write {key!r}: An error occurred (InternalError)")
        super().put_bytes(key, content, content_type=content_type)


def test_a_write_check_names_only_the_bucket_that_refuses_and_leaves_nothing() -> None:
    images, compute, screenshots = FakeObjectStore(), _FullStore(), FakeObjectStore()
    stores = {"job images": images, "checkpoints and outputs": compute, "screenshots": screenshots}

    failed = compute_watch.failed_writes(stores)

    assert failed.startswith("checkpoints and outputs: ") and "InternalError" in failed
    assert "job images" not in failed and "screenshots" not in failed
    compute.full = False
    assert compute_watch.failed_writes(stores) is None
    assert [store.list_prefix("") for store in stores.values()] == [[], [], []]


def test_a_write_check_that_breaks_is_a_failure() -> None:
    class Broken(FakeObjectStore):
        def quick(self) -> FakeObjectStore:
            raise RuntimeError("no such setting")

    good = FakeObjectStore()
    assert "RuntimeError" in compute_watch.failed_writes({"job images": Broken(), "screenshots": good})


def test_a_full_store_opens_an_alert_while_the_count_looks_fine(db_session: Session) -> None:
    """krater#227: 75% counted, every upload refused, and no alert."""
    slack = FakeSlackClient()
    store = _FullStore()
    _put(store, "projects/x/a", 900)
    compute_watch.record_storage(db_session, store, None, now=NOW)
    db_session.execute(sa.update(StorageUsage).values(bytes=int(0.75 * 1024**3)))
    settings = Settings(compute_store_capacity_gb=1)

    def run(minutes: int) -> list[str]:
        """What the worker's `storage_write_check` and `ops_watch` do."""
        now = NOW + timedelta(minutes=minutes)
        failed = compute_watch.failed_writes({"checkpoints and outputs": store})
        if failed is not None:
            ops_alerts.record_failure(db_session, "storage_writes", failed, now=now)
        else:
            ops_alerts.record_success(db_session, "storage_writes", now=now)
        return [key for key in _watch(db_session, slack, now, settings) if key.startswith("stor")]

    assert run(0) == [] and run(5) == []  # a short fault pages nobody
    assert run(10) == ["storage_writes"]
    assert "doesn't take writes" in _last(slack) and "checkpoints and outputs" in _last(slack)

    store.full = False
    assert run(15) == [] and run(20) == []
    assert run(26) == ["storage_writes"]
    assert "cleared" in _last(slack)


# -- Channel notices -----------------------------------------------------------------------------------------------


def _notice(db_session: Session, project, member: Actor, action: str, **payload) -> None:
    db_session.add(
        AuditEvent(
            action=action,
            project_id=project.id,
            payload={"job_id": "j1", "job_name": "train", "owner_id": str(member.user.id), **payload},
        )
    )
    db_session.flush()


def test_job_ended_and_idle_notices_mention_whoever_submitted_it(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover")
    member.user.slack_user_id = "U_OWNER"
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover")
    _notice(db_session, project, member, AUDIT_JOB_ENDED, state="failed", reason="Exited with 1.", spend_cents=125)
    _notice(db_session, project, member, AUDIT_JOB_IDLE, minutes=30, gpu_util=0, hourly_microusd=250_000)

    slack_notify.sync_box_notifications(db_session, slack_client)
    slack_notify.sync_box_notifications(db_session, slack_client)

    texts = sorted(m["blocks"][0]["text"]["text"] for m in slack_client.messages.values())
    assert len(texts) == 2
    failed = next(t for t in texts if "Job failed" in t)
    assert "<@U_OWNER>" in failed and "Exited with 1." in failed and "$1.25" in failed
    idle = next(t for t in texts if "GPU idle" in t)
    assert "30 minutes" in idle and "$0.25/h" in idle


@pytest.mark.parametrize(
    ("idle", "says"),
    [
        (
            [1, 2, 3],
            "the GPUs of all 3 machines of *train* have been under 5% use for 30 minutes while the machines bill "
            "$0.45/h together.",
        ),
        (
            [2, 3],
            "the GPUs of 2 of the 3 machines of *train* (machines 2 and 3) have been under 5% use for 30 minutes "
            "while those bill $0.45/h together.",
        ),
        (
            [2],
            "the GPU of 1 of the 3 machines of *train* (machine 2) has been under 5% use for 30 minutes while that "
            "machine bills $0.45/h.",
        ),
    ],
)
def test_an_idle_notice_says_which_machines_of_the_job(db_session: Session, member: Actor, idle, says) -> None:
    project = new_project(db_session, member, title="Rover")
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover")
    _notice(
        db_session, project, member, AUDIT_JOB_IDLE, minutes=30, hourly_microusd=450_000, machines=3, idle_machines=idle
    )

    slack_notify.sync_box_notifications(db_session, slack_client)

    (message,) = slack_client.messages.values()
    assert says in message["blocks"][0]["text"]["text"]


def test_a_succeeded_job_notice_leaves_out_the_reason(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover")
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover")
    _notice(db_session, project, member, AUDIT_JOB_ENDED, state="succeeded", reason="Exited with 0.", spend_cents=9)

    slack_notify.sync_box_notifications(db_session, slack_client)

    (message,) = slack_client.messages.values()
    text = message["blocks"][0]["text"]["text"]
    assert "Job finished" in text and "Exited with 0" not in text and "Job owner" in text


def _messaged(db_session: Session, member: Actor, setting: int, *states: str, slack=None, at=None):
    """Job-ended notices for `states`, synced to the submitter with `dm_job_endings` at `setting`."""
    project = new_project(db_session, member, title="Rover")
    member.user.slack_user_id = "U_OWNER"
    _settings_row(db_session).dm_job_endings = setting
    for state in states:
        db_session.add(
            AuditEvent(
                action=AUDIT_JOB_ENDED,
                project_id=project.id,
                created_at=at or datetime.now(UTC),
                payload={
                    "job_id": "j1",
                    "job_name": f"job-{state}",
                    "owner_id": str(member.user.id),
                    "state": state,
                    "reason": "Exited with 1.",
                    "spend_cents": 10,
                },
            )
        )
    db_session.flush()
    slack = slack or FakeSlackClient()
    slack_notify.sync_job_ending_messages(db_session, slack)
    return slack


def _dms(slack: FakeSlackClient) -> list[str]:
    return sorted(m["text"] for (channel, _), m in slack.messages.items() if channel == "U_OWNER")


def test_submitters_arent_messaged_by_default(db_session: Session, member: Actor) -> None:
    assert _dms(_messaged(db_session, member, 0, "failed", "succeeded")) == []


def test_failures_only_messages_the_submitter_once_about_a_failure(db_session: Session, member: Actor) -> None:
    slack = _messaged(db_session, member, 1, "failed", "succeeded")
    slack_notify.sync_job_ending_messages(db_session, slack)

    dms = _dms(slack)
    assert len(dms) == 1 and "Job failed" in dms[0] and "job-failed" in dms[0]


def test_always_messages_every_ending(db_session: Session, member: Actor) -> None:
    dms = _dms(_messaged(db_session, member, 2, "failed", "succeeded", "cancelled"))
    assert len(dms) == 3


def test_jobs_that_ended_before_the_window_arent_messaged(db_session: Session, member: Actor) -> None:
    old = datetime.now(UTC) - slack_notify.DIRECT_MESSAGE_WINDOW - timedelta(minutes=1)
    assert _dms(_messaged(db_session, member, 2, "failed", at=old)) == []


def test_a_message_slack_refuses_is_tried_again(db_session: Session, member: Actor, monkeypatch) -> None:
    from krater.slack.errors import SlackRequestFailedError

    slack = FakeSlackClient()
    real = slack.post_message

    def refuse(channel_id, **kwargs):
        raise SlackRequestFailedError("messages_tab_disabled")

    monkeypatch.setattr(slack, "post_message", refuse)
    _messaged(db_session, member, 2, "failed", slack=slack)
    monkeypatch.setattr(slack, "post_message", real)
    slack_notify.sync_job_ending_messages(db_session, slack)

    assert len(_dms(slack)) == 1
