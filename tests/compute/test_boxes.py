"""Interactive boxes against FakeVast: launch, SSH, idle stop with a workspace sync, resume, move, and the rules that
protect a stopped box's disk."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from krater.compute import runner_api, scheduler
from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ProjectStatus,
)
from krater.providers import ProviderUnavailableError
from krater.services import boxes, compute_halt, compute_jobs, compute_settings, provider_settings, ssh_keys, stats
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, _instance, _pass, _submit, _token


def _box(db_session, member, project, **overrides):  # noqa: F811
    overrides.setdefault("kind", ComputeJobKind.BOX)
    overrides.setdefault("command", None)
    overrides.setdefault("max_runtime_minutes", 7 * 24 * 60)
    return _submit(db_session, member, project, **overrides)


def _running_box(db_session, member, project, client, fake):  # noqa: F811
    job = _box(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(
        row.provider_instance_id,
        "running",
        public_ipaddr="198.51.100.7",
        ports={"22/tcp": [{"HostIp": "0.0.0.0", "HostPort": "41022"}]},
    )
    instance = runner_api.authenticate(db_session, _token(fake, row))
    runner_api.start(db_session, instance, now=NOW + timedelta(minutes=1), settings=get_settings())
    _pass(db_session, client, NOW + timedelta(minutes=2))
    return job, row


def _beat(db_session, row, minute, **beat):
    beat = {"gpu_util": 0, "sessions": 0, **beat}
    return runner_api.heartbeat(db_session, row, beat, now=NOW + timedelta(minutes=minute))


def _events(db_session, job) -> list[str]:
    return list(
        db_session.scalars(sa.select(ComputeEvent.kind).where(ComputeEvent.job_id == job.id).order_by(ComputeEvent.at))
    )


def test_a_box_launches_in_ssh_mode_with_its_runner_in_the_background(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    job = _box(db_session, member, project)

    _pass(db_session, client)

    created = fake.instances[_instance(db_session, job).provider_instance_id]
    assert created["runtype"] == "ssh_direct"
    assert "nohup" in created["onstart"] and created["args"] is None
    assert fake.search_bodies[-1]["direct_port_count"] == {"gte": 1}


def test_no_boxes_while_the_vast_account_has_ssh_keys(db_session, member, project, client, fake) -> None:  # noqa: F811
    fake.account_ssh_keys = [{"id": 1, "public_key": "ssh-ed25519 AAAA someone"}]
    job = _box(db_session, member, project)

    _pass(db_session, client)

    assert job.state is ComputeJobState.QUEUED
    assert "SSH keys" in job.state_reason
    assert fake.instances == {}


def test_the_box_records_where_to_ssh_and_gets_its_owners_keys(db_session, member, project, client, fake) -> None:  # noqa: F811
    key = ed25519.Ed25519PrivateKey.generate().public_key()
    text = key.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    ssh_keys.add_key(db_session, member, name="laptop", text=text)

    job, row = _running_box(db_session, member, project, client, fake)

    assert (row.ssh_host, row.ssh_port) == ("198.51.100.7", 41022)
    info = runner_api.start(db_session, row, now=NOW + timedelta(minutes=3), settings=get_settings())
    assert info.ssh_keys == (text,)
    assert info.stop_grace_seconds == 0  # one machine: the runner's own 30 seconds


def test_an_idle_box_saves_its_workspace_then_stops(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)

    for minute in range(3, 34):
        _beat(db_session, row, minute)
        _pass(db_session, client, NOW + timedelta(minutes=minute))
    assert row.stop_requested_at is not None and job.state is ComputeJobState.RUNNING
    assert _beat(db_session, row, 34).sync is True

    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=34, seconds=30))
    _pass(db_session, client, NOW + timedelta(minutes=35))

    assert row.state is ComputeInstanceState.STOPPED and job.state is ComputeJobState.STOPPED
    assert fake.instances[row.provider_instance_id]["intended_status"] == "stopped"
    assert "saved" in job.state_reason and "not confirmed" not in job.state_reason


def test_activity_keeps_a_box_running(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)

    for minute in range(3, 60):
        _beat(db_session, row, minute, sessions=1 if minute % 20 == 0 else 0, gpu_util=50 if minute % 25 == 0 else 0)
        _pass(db_session, client, NOW + timedelta(minutes=minute))

    assert row.stop_requested_at is None and job.state is ComputeJobState.RUNNING


def test_a_runner_that_never_confirms_the_sync_is_stopped_at_the_deadline(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=5))

    _beat(db_session, row, 10)
    _pass(db_session, client, NOW + timedelta(minutes=10))
    assert row.state is ComputeInstanceState.RUNNING
    _beat(db_session, row, 15)
    _pass(db_session, client, NOW + timedelta(minutes=15))

    assert row.state is ComputeInstanceState.STOPPED
    assert "not confirmed saved" in job.state_reason


def test_a_stopped_box_bills_disk_only(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    before = row.accrued_microusd

    _pass(db_session, client, NOW + timedelta(minutes=64))

    assert row.accrued_microusd - before == row.disk_microusd


def test_resume_restarts_the_same_machine_and_the_runner_must_start_again(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))

    compute_jobs.resume_box(db_session, member, job=job, now=NOW + timedelta(minutes=10), weave_client=current_weave[0])
    _pass(db_session, client, NOW + timedelta(minutes=11))  # asks Vast to start it
    _pass(db_session, client, NOW + timedelta(minutes=12))  # sees it running

    assert row.state is ComputeInstanceState.RUNNING and job.state is ComputeJobState.RUNNING
    assert row.runner_starts_needed == row.runner_starts + 1
    runner_api.start(db_session, row, now=NOW + timedelta(minutes=12, seconds=20), settings=get_settings())
    for minute in range(13, 25):
        _beat(db_session, row, minute, sessions=1)
        _pass(db_session, client, NOW + timedelta(minutes=minute))
    assert job.state is ComputeJobState.RUNNING


def test_resume_waits_for_the_teams_verification(db_session, member, project, client, fake) -> None:  # noqa: F811
    from krater.services.errors import VerificationRequired

    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    current_weave[0].set_verification_status(member.user.weave_sub, "pending")

    with pytest.raises(VerificationRequired):
        compute_jobs.resume_box(
            db_session, member, job=job, now=NOW + timedelta(minutes=10), weave_client=current_weave[0]
        )

    assert row.start_requested_at is None and job.state is ComputeJobState.STOPPED


def test_resume_when_the_gpu_is_taken_tells_the_member_and_keeps_the_disk(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    fake.gpu_taken[row.provider_instance_id] = True

    compute_jobs.resume_box(db_session, member, job=job, now=NOW + timedelta(minutes=10), weave_client=current_weave[0])
    for minute in range(11, 22):
        _pass(db_session, client, NOW + timedelta(minutes=minute))

    assert job.state is ComputeJobState.STOPPED and row.state is ComputeInstanceState.STOPPED
    assert "GPU is taken" in job.state_reason and "workspace saved at" in job.state_reason
    assert row.provider_instance_id in fake.instances  # never destroyed on its own
    assert "resume_blocked" in _events(db_session, job)


def test_moving_a_stopped_box_starts_it_elsewhere_resumed(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))

    compute_jobs.move_box(db_session, member, job=job, now=NOW + timedelta(minutes=10))
    _pass(db_session, client, NOW + timedelta(minutes=11))

    assert row.state is ComputeInstanceState.DESTROYED
    new = _instance(db_session, job)
    assert new.attempt == 2 and new.provider_instance_id in fake.instances
    assert "KRATER_RESUMED=1" in fake.instances[new.provider_instance_id]["env"]


def test_a_box_cancelled_while_it_is_being_stopped_stays_cancelled(
    db_session, member, project, client, fake, monkeypatch
) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    row.stop_requested_at, row.stop_reason = NOW + timedelta(minutes=3), "idle for 60 minutes"
    row.last_synced_at = NOW + timedelta(minutes=4)
    db_session.flush()
    stop = client.stop_instance

    def cancelled_meanwhile(instance_id):
        db_session.execute(
            sa.update(ComputeJob)
            .where(ComputeJob.id == job.id)
            .values(state=ComputeJobState.CANCELLED, state_reason="Cancelled by a member.")
            .execution_options(synchronize_session=False)
        )
        return stop(instance_id)

    monkeypatch.setattr(client, "stop_instance", cancelled_meanwhile)
    _pass(db_session, client, NOW + timedelta(minutes=5))

    db_session.refresh(job)
    assert job.state is ComputeJobState.CANCELLED and job.state_reason == "Cancelled by a member."
    assert row.state is ComputeInstanceState.DESTROYED and fake.instances == {}


def test_a_box_cancelled_while_moving_stays_cancelled(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    compute_jobs.move_box(db_session, member, job=job, now=NOW + timedelta(minutes=10))

    compute_jobs.cancel_job(db_session, member, job=job, now=NOW + timedelta(minutes=10, seconds=30))
    _pass(db_session, client, NOW + timedelta(minutes=11))
    _pass(db_session, client, NOW + timedelta(minutes=12))

    assert row.state is ComputeInstanceState.DESTROYED
    assert job.state is ComputeJobState.CANCELLED
    assert _instance(db_session, job).id == row.id  # nothing rented again


def test_a_box_started_outside_krater_is_billed_and_stopped_again(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    _pass(db_session, client, NOW + timedelta(minutes=5))
    fake.set_status(row.provider_instance_id, "running", intended_status="running")  # the member used the container key
    before = row.accrued_microusd

    _pass(db_session, client, NOW + timedelta(minutes=65))

    assert row.state is ComputeInstanceState.STOPPED
    assert fake.instances[row.provider_instance_id]["intended_status"] == "stopped"
    assert row.accrued_microusd - before >= row.gpu_microusd  # an hour of GPU on top of the disk
    assert "unexpected_start" in _events(db_session, job)


def test_a_stopped_box_is_destroyed_after_the_destroy_time_with_a_warning_first(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))

    _pass(db_session, client, NOW + timedelta(minutes=4, hours=23, seconds=30))
    assert "destroy_soon" in _events(db_session, job) and row.state is ComputeInstanceState.STOPPED
    _pass(db_session, client, NOW + timedelta(minutes=5, hours=24))

    assert row.state is ComputeInstanceState.DESTROYED
    assert job.state is ComputeJobState.CANCELLED and "its saved /workspace stays" in job.state_reason


def _stopped_at_minute_3(db_session, member, project, client, fake):
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    assert row.stopped_at == NOW + timedelta(minutes=4)
    return job, row


@pytest.mark.parametrize("late", ["worker down", "shorter destroy time"])
def test_a_late_warning_still_gives_a_full_hour(db_session, member, admin, project, client, fake, late: str) -> None:
    job, row = _stopped_at_minute_3(db_session, member, project, client, fake)
    hours = 24
    if late == "worker down":
        warned = NOW + timedelta(hours=30)
    else:
        warned = NOW + timedelta(hours=10)
        _pass(db_session, client, warned - timedelta(minutes=1))
        hours = 5
        compute_settings.set_project_overrides(
            db_session, admin, project=project, overrides={"box_destroy_hours": hours}, reason="storage costs"
        )
    # Before the warning, the pages already count the hour that it will give.
    assert boxes.destroy_at(db_session, row, hours, now=warned) == warned + timedelta(hours=1)

    _pass(db_session, client, warned)
    (soon,) = _notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON)
    assert soon.payload["destroy_at"] == (warned + timedelta(hours=1)).isoformat()
    _pass(db_session, client, warned + timedelta(minutes=59))
    assert row.state is ComputeInstanceState.STOPPED
    assert boxes.destroy_at(db_session, row, hours, now=warned + timedelta(minutes=59)) == warned + timedelta(hours=1)

    # Nothing posted the notice to Slack, and that keeps no box.
    _pass(db_session, client, warned + timedelta(hours=1))
    assert row.state is ComputeInstanceState.DESTROYED and job.state is ComputeJobState.CANCELLED
    assert len(_notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON)) == 1


@pytest.mark.parametrize("what", ["all compute", "one provider"])
def test_a_halt_does_not_use_up_the_hour_after_the_warning(
    db_session, member, admin, project, client, fake, monkeypatch, what: str
) -> None:
    job, row = _stopped_at_minute_3(db_session, member, project, client, fake)
    warned = NOW + timedelta(hours=23, minutes=5)
    _pass(db_session, client, warned)
    halt, extra = (compute_halt, {}) if what == "all compute" else (provider_settings, {"provider": "vast"})

    halt.pause(db_session, admin, reason="Off.", now=warned + timedelta(minutes=10), **extra)
    with monkeypatch.context() as patch:  # an outage is a likely reason to stop compute

        def down(*_, **__):
            raise ProviderUnavailableError("down")

        patch.setattr(client, "list_instances", down)
        patch.setattr(client, "show_instance", down)
        for minutes in (11, 12, 70):
            at = warned + timedelta(minutes=minutes)
            _pass(db_session, client, at)
            assert boxes.destroy_at(db_session, row, 24, now=at) == at + timedelta(hours=1)
    assert _events(db_session, job).count("destroy_not_soon") == 1
    halt.resume(db_session, admin, reason="Back on.", now=warned + timedelta(minutes=90), **extra)

    again = warned + timedelta(minutes=91)
    _pass(db_session, client, again)
    notices = _notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON)
    assert {n.payload["destroy_at"] for n in notices} == {
        (at + timedelta(hours=1)).isoformat() for at in (warned, again)
    }
    _pass(db_session, client, again + timedelta(minutes=59))
    assert row.state is ComputeInstanceState.STOPPED
    _pass(db_session, client, again + timedelta(hours=1))
    assert row.state is ComputeInstanceState.DESTROYED
    # It was stopped for a good deal longer than the 24 hours of the limit.
    assert job.state_reason.startswith("Destroyed after 25 hours stopped")
    (destroyed,) = _notices(db_session, compute_jobs.AUDIT_BOX_DESTROYED)
    assert destroyed.payload["stopped_hours"] == 25


def test_a_warning_does_not_come_back_when_a_longer_destroy_time_is_made_shorter(
    db_session, member, admin, project, client, fake
) -> None:
    _, row = _stopped_at_minute_3(db_session, member, project, client, fake)

    def limit(hours: int) -> None:
        compute_settings.set_project_overrides(
            db_session, admin, project=project, overrides={"box_destroy_hours": hours}, reason="r"
        )

    _pass(db_session, client, NOW + timedelta(hours=23, minutes=5))
    limit(48)
    _pass(db_session, client, NOW + timedelta(hours=23, minutes=30))
    limit(24)
    again = NOW + timedelta(hours=30)
    _pass(db_session, client, again)
    assert row.state is ComputeInstanceState.STOPPED
    assert len(_notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON)) == 2
    _pass(db_session, client, again + timedelta(hours=1))
    assert row.state is ComputeInstanceState.DESTROYED


@pytest.mark.parametrize("asked", ["start_requested_at", "destroy_requested_at"])
def test_a_resume_or_move_that_lands_during_the_pass_wins_over_the_destroy(
    db_session, member, project, client, fake, monkeypatch, asked: str
) -> None:
    job, row = _stopped_at_minute_3(db_session, member, project, client, fake)
    warned = NOW + timedelta(hours=23, minutes=5)
    _pass(db_session, client, warned)
    ended_meanwhile = scheduler.Scheduler._ended_meanwhile

    def asked_just_before_the_lock(self, instance, its_job):
        db_session.execute(
            sa.update(ComputeInstance)
            .where(ComputeInstance.id == instance.id)
            .values({asked: warned + timedelta(hours=1)})
            .execution_options(synchronize_session=False)
        )
        return ended_meanwhile(self, instance, its_job)

    monkeypatch.setattr(scheduler.Scheduler, "_ended_meanwhile", asked_just_before_the_lock)
    _pass(db_session, client, warned + timedelta(hours=1))

    assert row.state is ComputeInstanceState.STOPPED and job.state is ComputeJobState.STOPPED
    assert getattr(row, asked) is not None


@pytest.mark.parametrize("why", ["cancelled", "project ended"])
def test_a_box_ended_for_another_reason_waits_for_no_warning(
    db_session, member, project, client, fake, why: str
) -> None:
    job, row = _stopped_at_minute_3(db_session, member, project, client, fake)
    if why == "cancelled":
        compute_jobs.cancel_job(db_session, member, job=job, now=NOW + timedelta(minutes=5))
    else:
        project.status = ProjectStatus.COMPLETED
        db_session.flush()

    _pass(db_session, client, NOW + timedelta(minutes=6))

    assert row.state is ComputeInstanceState.DESTROYED
    assert _notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON) == []


def test_a_longer_destroy_time_gets_a_new_warning(db_session, member, admin, project, client, fake) -> None:
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))

    def warnings() -> int:
        return len(_notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON))

    _pass(db_session, client, NOW + timedelta(minutes=4, hours=23, seconds=30))
    assert warnings() == 1

    compute_settings.set_project_overrides(
        db_session, admin, project=project, overrides={"box_destroy_hours": 48}, reason="more time"
    )
    _pass(db_session, client, NOW + timedelta(hours=46))
    assert warnings() == 1 and row.state is ComputeInstanceState.STOPPED  # not within the hour yet
    for minute in (0, 1):
        _pass(db_session, client, NOW + timedelta(hours=47, minutes=5 + minute))
    assert warnings() == 2 and row.state is ComputeInstanceState.STOPPED
    _pass(db_session, client, NOW + timedelta(hours=48, minutes=5))
    assert row.state is ComputeInstanceState.DESTROYED


def test_a_box_resumed_and_stopped_again_gets_a_new_destroy_warning(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)

    def stop(at) -> None:
        compute_jobs.stop_box(db_session, member, job=job, now=at)
        runner_api.synced(db_session, row, now=at + timedelta(seconds=10))
        _pass(db_session, client, at + timedelta(minutes=1))
        assert row.state is ComputeInstanceState.STOPPED

    def warnings() -> int:
        return len(_notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON))

    stop(NOW + timedelta(minutes=3))
    soon = NOW + timedelta(minutes=4, hours=23, seconds=30)
    _pass(db_session, client, soon)
    _pass(db_session, client, soon + timedelta(minutes=1))
    assert warnings() == 1

    # A resume that fails leaves the same stop, whose warning was sent.
    fake.gpu_taken[row.provider_instance_id] = True
    compute_jobs.resume_box(db_session, member, job=job, now=soon + timedelta(minutes=2), weave_client=current_weave[0])
    for minute in range(3, 15):
        _pass(db_session, client, soon + timedelta(minutes=minute))
    assert job.state is ComputeJobState.STOPPED and row.start_requested_at is None
    assert warnings() == 1

    fake.gpu_taken[row.provider_instance_id] = False
    resumed = soon + timedelta(minutes=20)
    compute_jobs.resume_box(db_session, member, job=job, now=resumed, weave_client=current_weave[0])
    _pass(db_session, client, resumed + timedelta(minutes=1))
    _pass(db_session, client, resumed + timedelta(minutes=2))
    assert job.state is ComputeJobState.RUNNING and row.stopped_at is None
    runner_api.start(db_session, row, now=resumed + timedelta(minutes=2, seconds=20), settings=get_settings())

    stop(resumed + timedelta(minutes=3))
    again = resumed + timedelta(minutes=4, hours=22, seconds=30)
    _pass(db_session, client, again)
    assert warnings() == 1  # not within the hour yet
    _pass(db_session, client, again + timedelta(hours=1))
    _pass(db_session, client, again + timedelta(hours=1, minutes=1))
    assert warnings() == 2 and row.state is ComputeInstanceState.STOPPED
    assert _notices(db_session, compute_jobs.AUDIT_BOX_DESTROYED) == []

    _pass(db_session, client, again + timedelta(hours=2, minutes=1))
    assert row.state is ComputeInstanceState.DESTROYED
    assert len(_notices(db_session, compute_jobs.AUDIT_BOX_DESTROYED)) == 1


def test_a_silent_runner_stops_a_box_instead_of_destroying_it(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    _beat(db_session, row, 3, sessions=1)

    for minute in range(3, 35):
        _pass(db_session, client, NOW + timedelta(minutes=minute))

    assert row.state is ComputeInstanceState.STOPPED and job.state is ComputeJobState.STOPPED
    assert row.provider_instance_id in fake.instances


def test_a_box_that_stopped_itself_without_krater_shows_as_stopped(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    _beat(db_session, row, 3, sessions=1)
    fake.set_status(row.provider_instance_id, "stopped", intended_status="stopped")

    _pass(db_session, client, NOW + timedelta(minutes=200))

    assert row.state is ComputeInstanceState.STOPPED and job.state is ComputeJobState.STOPPED
    assert "Stopped itself" in job.state_reason and "resume it" in job.state_reason
    assert row.provider_instance_id in fake.instances  # its disk is kept
    assert "self_stopped" in _events(db_session, job)


def test_only_boxes_stop_and_resume(db_session, member, project) -> None:  # noqa: F811
    from krater.services.errors import InvalidState

    job = _submit(db_session, member, project)
    with pytest.raises(InvalidState):
        compute_jobs.stop_box(db_session, member, job=job, now=NOW)


def test_max_runtime_counts_running_time_only(db_session, member, project, client, fake) -> None:  # noqa: F811
    job = _box(db_session, member, project, max_runtime_minutes=8 * 60)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    runner_api.start(db_session, row, now=NOW + timedelta(minutes=1), settings=get_settings())
    for minute in range(2, 63):
        _beat(db_session, row, minute, sessions=1)
        _pass(db_session, client, NOW + timedelta(minutes=minute))
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=63))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=63, seconds=5))
    _pass(db_session, client, NOW + timedelta(minutes=64))
    assert row.state is ComputeInstanceState.STOPPED

    later = NOW + timedelta(hours=11)
    compute_jobs.resume_box(db_session, member, job=job, now=later, weave_client=current_weave[0])
    _pass(db_session, client, later + timedelta(minutes=1))
    _pass(db_session, client, later + timedelta(minutes=2))
    runner_api.start(db_session, row, now=later + timedelta(minutes=2, seconds=10), settings=get_settings())
    _beat(db_session, row, 11 * 60 + 3, sessions=1)
    _pass(db_session, client, later + timedelta(minutes=3))

    assert job.state is ComputeJobState.RUNNING and row.state is ComputeInstanceState.RUNNING


def test_a_box_at_its_max_runtime_is_stopped_not_destroyed(db_session, member, project, client, fake) -> None:  # noqa: F811
    job = _box(db_session, member, project, max_runtime_minutes=30)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    runner_api.start(db_session, row, now=NOW + timedelta(minutes=1), settings=get_settings())
    for minute in range(2, 34):
        _beat(db_session, row, minute, sessions=1)
        _pass(db_session, client, NOW + timedelta(minutes=minute))
    assert row.stop_requested_at is not None
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=34))
    _pass(db_session, client, NOW + timedelta(minutes=35))

    assert row.state is ComputeInstanceState.STOPPED and job.state is ComputeJobState.STOPPED
    assert "max runtime" in job.state_reason
    assert row.provider_instance_id in fake.instances


def test_vasts_lag_after_a_stop_is_not_a_member_restart(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    fake.lag_stops = True
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))  # Krater stops it; Vast still says running
    before = row.accrued_microusd

    _pass(db_session, client, NOW + timedelta(minutes=5))

    assert row.state is ComputeInstanceState.STOPPED
    assert "unexpected_start" not in _events(db_session, job)
    assert row.accrued_microusd - before < row.gpu_microusd / 60  # disk only


def test_a_failing_ssh_key_check_refuses_boxes_but_not_jobs(db_session, member, project, fake) -> None:  # noqa: F811
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v0/ssh/":
            return httpx.Response(502, text="bad gateway")
        return fake.handle(request)

    client = fake.client()
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    box = _box(db_session, member, project)
    job = _submit(db_session, member, project, now=NOW + timedelta(seconds=1))

    _pass(db_session, client, NOW + timedelta(seconds=2))

    assert box.state is ComputeJobState.QUEUED
    assert job.state is ComputeJobState.STARTING


def _notices(db_session, action):
    from krater.models import AuditEvent

    return db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == action)).all()


def test_an_idle_stop_and_the_destroy_are_noticed_for_slack_but_a_members_stop_is_not(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    for minute in range(3, 35):
        _beat(db_session, row, minute)
        _pass(db_session, client, NOW + timedelta(minutes=minute))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=34, seconds=30))
    _pass(db_session, client, NOW + timedelta(minutes=35))

    (stopped,) = _notices(db_session, compute_jobs.AUDIT_BOX_STOPPED)
    assert stopped.payload["job_name"] == job.name and stopped.payload["synced"] is True
    assert "idle" in stopped.payload["reason"]
    # What the Slack notice needs to say what the box costs while stopped and when it goes.
    assert stopped.payload["disk_microusd"] == row.disk_microusd
    assert stopped.payload["stopped_at"] == row.stopped_at.isoformat()

    _pass(db_session, client, NOW + timedelta(minutes=35, hours=23, seconds=30))
    (soon,) = _notices(db_session, compute_jobs.AUDIT_BOX_DESTROY_SOON)
    assert soon.payload["destroy_at"].startswith("2026")
    _pass(db_session, client, NOW + timedelta(minutes=36, hours=24))
    assert len(_notices(db_session, compute_jobs.AUDIT_BOX_DESTROYED)) == 1


def test_a_box_the_member_stops_gets_no_notice(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))

    assert job.state is ComputeJobState.STOPPED
    assert _notices(db_session, compute_jobs.AUDIT_BOX_STOPPED) == []


def test_a_box_whose_machine_only_looked_stopped_keeps_running(db_session, member, project, client, fake) -> None:  # noqa: F811
    """Production, 2026-11-15 (Sh35): Vast reported an on-demand box's machine not running for one pass, then running
    again. Its container never restarted, so the runner never started again: it kept sending heartbeats. Krater
    waited for a start, and after the runner start deadline stopped the box mid-run without saving /workspace."""
    job, row = _running_box(db_session, member, project, client, fake)
    vast_id = row.provider_instance_id
    _beat(db_session, row, 3, gpu_util=99)
    fake.set_status(vast_id, "offline")  # the host lost contact with Vast for a moment

    _pass(db_session, client, NOW + timedelta(minutes=4))
    assert job.state is ComputeJobState.PAUSED

    fake.set_status(vast_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=5))
    assert job.state is ComputeJobState.RUNNING
    for minute in range(6, 40):  # well past the runner start deadline, the same runner reporting throughout
        _beat(db_session, row, minute - 0.5, gpu_util=99)
        _pass(db_session, client, NOW + timedelta(minutes=minute))

    assert job.state is ComputeJobState.RUNNING and row.state is ComputeInstanceState.RUNNING
    assert fake.instances[vast_id]["intended_status"] == "running"
    assert row.runner_starts_needed == row.runner_starts
    assert _events(db_session, job).count("runner_kept_running") == 1
    assert "stopped" not in _events(db_session, job)


def test_a_box_whose_runner_really_didnt_start_again_is_still_stopped(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    """The other side: the container restarted and its runner never came back. Nothing has reported since the machine
    came back, so Krater stops the box as before."""
    job, row = _running_box(db_session, member, project, client, fake)
    vast_id = row.provider_instance_id
    _beat(db_session, row, 3)
    fake.set_status(vast_id, "offline")
    _pass(db_session, client, NOW + timedelta(minutes=4))
    fake.set_status(vast_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=5))

    for minute in range(6, 40):
        _pass(db_session, client, NOW + timedelta(minutes=minute))

    assert job.state is ComputeJobState.STOPPED and "didn't start again" in job.state_reason
    assert "runner_kept_running" not in _events(db_session, job)


def _stopped(db_session, member, project, client, fake):  # noqa: F811
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=10))
    _pass(db_session, client, NOW + timedelta(minutes=4))  # stops it
    _pass(db_session, client, NOW + timedelta(minutes=5))  # watches it stopped
    return job, row


def test_a_stopped_box_holds_only_its_disk_so_the_projects_other_jobs_can_start(
    db_session, member, project, client, fake, monkeypatch
) -> None:  # noqa: F811
    # Production, 2026-11-20: a box stopped by the network outage kept its week's hold, all its project had left, and
    # the project's next job and box waited with "$0.00 is free".
    monkeypatch.setattr("krater.services.budget.remaining_cents", lambda session, project: 1000)
    job, row = _running_box(db_session, member, project, client, fake)
    assert job.hold_cents == 1000  # a week's run costs more than the budget: it holds all of it
    waiting = _submit(db_session, member, project, now=NOW + timedelta(minutes=2, seconds=30))
    _pass(db_session, client, NOW + timedelta(minutes=3))
    assert waiting.state is ComputeJobState.QUEUED and waiting.state_reason.startswith("Waiting for budget")

    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=3, seconds=30))
    runner_api.synced(db_session, row, now=NOW + timedelta(minutes=3, seconds=40))
    _pass(db_session, client, NOW + timedelta(minutes=4))
    _pass(db_session, client, NOW + timedelta(minutes=5))

    destroy_hours = compute_settings.effective_policy(db_session, project).box_destroy_hours
    assert job.state is ComputeJobState.STOPPED
    assert job.hold_cents == job.spend_cents + -(-row.disk_microusd * destroy_hours // 10_000)
    _pass(db_session, client, NOW + timedelta(minutes=6))
    assert waiting.state is not ComputeJobState.QUEUED


def test_a_box_that_is_resuming_takes_its_place_among_the_projects_machines(
    db_session, member, project, client, fake
) -> None:  # noqa: F811
    from krater.models import ProjectComputeSettings
    from krater.services.errors import InvalidState

    boxes = [_stopped(db_session, member, project, client, fake) for _ in range(2)]
    db_session.add(ProjectComputeSettings(project_id=project.id, max_machines=1))
    db_session.flush()

    def resume(box):
        compute_jobs.resume_box(
            db_session, member, job=box[0], now=NOW + timedelta(minutes=7), weave_client=current_weave[0]
        )

    resume(boxes[0])
    with pytest.raises(InvalidState, match="already has 1 machines at once"):
        resume(boxes[1])
    resume(boxes[0])  # a second click

    assert boxes[1][1].start_requested_at is None
    assert _events(db_session, boxes[0][0]).count("resume_requested") == 1


@pytest.mark.parametrize("change", ["resume", "limits"])
def test_a_job_is_locked_before_its_project(db_session, member, project, client, fake, change: str) -> None:  # noqa: F811
    """As the scheduler and the spend accrual lock them. In the other order each could wait for the other."""
    now = NOW + timedelta(minutes=7)
    if change == "resume":
        job, _ = _stopped(db_session, member, project, client, fake)
    else:
        job, _ = _running_box(db_session, member, project, client, fake)
    locked = []

    def note(conn, cursor, statement, *_):
        if "FOR UPDATE" in statement or statement.startswith("UPDATE"):
            locked.append("project" if "projects" in statement else "job")

    connection = db_session.connection()
    sa.event.listen(connection, "before_cursor_execute", note)
    try:
        if change == "resume":
            compute_jobs.resume_box(db_session, member, job=job, now=now, weave_client=current_weave[0])
        else:
            compute_jobs.change_limits(db_session, member, job=job, now=now, max_runtime_minutes=6 * 24 * 60)
    finally:
        sa.event.remove(connection, "before_cursor_execute", note)

    assert "project" in locked and locked[0] == "job"


def test_resume_takes_a_runs_hold_again_and_waits_while_other_jobs_hold_the_budget(
    db_session, member, project, client, fake, monkeypatch
) -> None:  # noqa: F811
    from krater.services.errors import InvalidState

    monkeypatch.setattr("krater.services.budget.remaining_cents", lambda session, project: 1000)
    job, row = _stopped(db_session, member, project, client, fake)
    other = _submit(db_session, member, project, max_runtime_minutes=7 * 24 * 60, now=NOW + timedelta(minutes=5))
    _pass(db_session, client, NOW + timedelta(minutes=6))
    assert other.state is not ComputeJobState.QUEUED  # it holds everything the stopped box let go

    # Spend since leaves less free than the box's first hour, counting the disk hold it keeps for itself.
    left = other.hold_cents + 6
    monkeypatch.setattr("krater.services.budget.remaining_cents", lambda session, project: left)
    with pytest.raises(InvalidState, match="Resuming needs"):
        compute_jobs.resume_box(
            db_session, member, job=job, now=NOW + timedelta(minutes=7), weave_client=current_weave[0]
        )
    assert row.start_requested_at is None and job.state is ComputeJobState.STOPPED

    compute_jobs.cancel_job(db_session, member, job=other, now=NOW + timedelta(minutes=8))
    compute_jobs.resume_box(db_session, member, job=job, now=NOW + timedelta(minutes=9), weave_client=current_weave[0])
    assert row.start_requested_at is not None
    assert job.hold_cents > 500  # a run's hold again, not just its disk
    _pass(db_session, client, NOW + timedelta(minutes=10))  # resuming: the hold stays
    assert job.hold_cents > 500


def test_the_statistics_count_a_resumed_boxs_time_from_before_its_stop_too(
    db_session, member, project, client, fake
) -> None:
    """`krater.services.stats` rebuilds a machine's time from these events. Until the stop that is exactly the run time
    that the spend accrual adds up; the resume starts that again at 0."""
    job, row = _running_box(db_session, member, project, client, fake)
    compute_jobs.stop_box(db_session, member, job=job, now=NOW + timedelta(minutes=60))
    for minute in (20, 40, 60, 71):
        _beat(db_session, row, minute)
        _pass(db_session, client, NOW + timedelta(minutes=minute))
    assert row.state is ComputeInstanceState.STOPPED
    before = row.run_seconds

    def counted(minute: int) -> int:
        (machine,) = stats.machines(db_session, now=NOW + timedelta(minutes=minute))
        return machine.total_seconds

    assert before == counted(71) == counted(500) > 0

    compute_jobs.resume_box(
        db_session, member, job=job, now=NOW + timedelta(minutes=100), weave_client=current_weave[0]
    )
    _pass(db_session, client, NOW + timedelta(minutes=100))
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=101))
    _pass(db_session, client, NOW + timedelta(minutes=111))

    assert row.run_seconds == 600
    assert counted(111) == before + 600
