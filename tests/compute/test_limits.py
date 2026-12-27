"""What a job hears of its max runtime and spend cap, and how it is ended there (`krater.compute.limits`)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from krater.compute import limits, runner_api, spend
from krater.models import ComputeClusterState, ComputeInstanceState, ComputeJobKind, ComputeJobState
from krater.services import saved_files
from tests.compute.test_clusters import _running, fleet, on, partner  # noqa: F401
from tests.compute.test_scheduler import NOW, _pass, _running_job


def _beat(db_session, row, now, **said):
    said = {"phase": "running", "save_seconds": 20, **said}
    reply = runner_api.heartbeat(db_session, row, {k: v for k, v in said.items() if v is not None}, now=now)
    db_session.commit()
    return reply.limit


def test_a_heartbeat_says_how_long_the_job_has(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake, max_runtime_minutes=60)
    _pass(db_session, client, NOW + timedelta(minutes=15))  # it has run for 10
    # Counted on from the last pass, to the second.
    said = _beat(db_session, row, NOW + timedelta(minutes=15, seconds=20))
    assert said == {"in": 50 * 60 - 20, "why": "max runtime of 60 minutes", "most": 600}

    job.max_spend_cents = 3
    said = _beat(db_session, row, NOW + timedelta(minutes=15, seconds=20))
    assert said["why"] == "spend cap of $0.03"
    rate = row.gpu_microusd + row.disk_microusd
    left = (30_000 - row.accrued_microusd) * 3600 / rate - 20
    assert said["in"] == pytest.approx(left, abs=2)


def test_a_pause_doesnt_count_as_running(db_session, member, project, client, fake) -> None:  # noqa: F811
    _, row = _running_job(db_session, member, project, client, fake, max_runtime_minutes=60)
    paused = NOW + timedelta(minutes=15)
    _pass(db_session, client, paused)
    before = _beat(db_session, row, paused)["in"]
    row.state = ComputeInstanceState.PAUSED

    # It is back before the scheduler has seen that, and once it has.
    back = paused + timedelta(hours=2)
    assert _beat(db_session, row, back)["in"] == before
    spend.accrue(db_session, now=back)
    row.state = ComputeInstanceState.RUNNING
    assert _beat(db_session, row, back + timedelta(seconds=20))["in"] == before - 20


def test_a_short_job_is_stopped_at_most_a_quarter_ahead(db_session, member, project, client, fake) -> None:  # noqa: F811
    _, row = _running_job(db_session, member, project, client, fake, max_runtime_minutes=8)
    assert _beat(db_session, row, NOW + timedelta(minutes=5))["most"] == 120


@pytest.mark.parametrize("overrides", [{"smoke_minutes": 5}, {"kind": ComputeJobKind.BOX, "command": None}])
def test_a_smoke_test_and_a_box_hear_nothing_of_it(db_session, member, project, client, fake, overrides) -> None:  # noqa: F811
    _, row = _running_job(db_session, member, project, client, fake, **overrides)
    assert _beat(db_session, row, NOW + timedelta(minutes=6)) is None


@pytest.mark.parametrize("why, limit", [("max runtime of 60 minutes", {"max_runtime_minutes": 60}),
                                        ("spend cap of $0.03", {"max_spend_cents": 3})])  # fmt: skip
def test_a_job_still_saving_gets_ten_minutes_more(
    db_session,
    member,
    project,  # noqa: F811
    client,  # noqa: F811
    fake,  # noqa: F811
    why,
    limit,
) -> None:
    job, row = _running_job(db_session, member, project, client, fake, **limit)
    end = NOW + timedelta(seconds=_beat(db_session, row, NOW + timedelta(minutes=5))["in"]) + timedelta(minutes=5)

    now = end + timedelta(minutes=3)
    _beat(db_session, row, now, phase="saving")
    _pass(db_session, client, now)
    assert job.state is ComputeJobState.RUNNING and "saving its files" in job.state_reason

    runner_api.report_exit(db_session, row, 143, now=now, limit_stopped=True)
    assert job.state is ComputeJobState.FAILED and job.exit_code is None
    assert job.state_reason == f"Stopped at its {why}. Its files were saved first."
    _pass(db_session, client, now + timedelta(minutes=1))
    assert row.state is ComputeInstanceState.DESTROYED


@pytest.mark.parametrize("minutes, beat", [(11, {}), (3, {"save_seconds": None})])
def test_it_ends_when_that_time_is_over_or_its_runner_is_too_old(
    db_session,
    member,
    project,  # noqa: F811
    client,  # noqa: F811
    fake,  # noqa: F811
    minutes,
    beat,
) -> None:
    job, row = _running_job(db_session, member, project, client, fake, max_runtime_minutes=60)
    now = NOW + timedelta(minutes=65 + minutes)
    _beat(db_session, row, now, **beat)
    _pass(db_session, client, now)
    assert job.state is ComputeJobState.FAILED and "max runtime" in job.state_reason
    assert row.state is ComputeInstanceState.DESTROYED


def test_it_says_when_not_all_was_saved(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake, max_runtime_minutes=60)
    runner_api.report_exit(db_session, row, 143, now=NOW + timedelta(minutes=64), limit_stopped=True, saved=False)
    assert job.state_reason == "Stopped at its max runtime of 60 minutes."
    assert saved_files.warning(job).text == "Some files weren't saved."


def test_a_smoke_test_cant_end_that_way(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake, smoke_minutes=5)
    runner_api.report_exit(db_session, row, 143, now=NOW + timedelta(minutes=9), limit_stopped=True)
    assert "exited with code 143" in job.state_reason


def test_a_clusters_machines_stop_early_enough_to_save(db_session, member, project, fleet) -> None:  # noqa: F811
    site, cluster = _running(db_session, member, project, fleet, 2, 0, max_runtime_minutes=60)
    rows = [job.instances[-1] for job in cluster.members]
    rows[1].last_heartbeat = {**(rows[1].last_heartbeat or {}), "save_seconds": 200}
    longest = max(row.run_seconds + (site.now - row.accrued_until).total_seconds() for row in rows)
    end = site.now + timedelta(seconds=3600 - longest)

    lead = timedelta(seconds=200) + limits.CLUSTER_MARGIN
    assert limits.cluster_due(db_session, rows, now=end - lead - timedelta(seconds=2)) is None
    assert limits.cluster_due(db_session, rows, now=end - lead).what == "max runtime of 60 minutes"


def test_a_clusters_machines_save_at_its_max_runtime(db_session, member, project, fleet) -> None:  # noqa: F811
    site, cluster = _running(db_session, member, project, fleet, 2, 0, max_runtime_minutes=10)
    ended = None
    for _ in range(12):
        site.run(1)
        if cluster.state is ComputeClusterState.FAILED:
            ended = ended or [job.state for job in cluster.members]
    assert cluster.state_reason == "Stopped at its max runtime of 10 minutes."
    # None was destroyed under its files: each saved and reported its end.
    assert {row.destroy_reason for job in cluster.members for row in job.instances} <= {"job failed", None}
