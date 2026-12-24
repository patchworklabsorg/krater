"""What the job page and `krater logs` say until the command runs (`krater.compute.preparing`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from krater.compute import clusters, preparing
from krater.models import ComputeClusterState, ComputeInstanceState, ComputeJobKind, ComputeJobState

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def _job(*, job=None, **machine):
    row = {
        "is_live": True,
        "state": ComputeInstanceState.RUNNING,
        "runner_starts": 1,
        "runner_starts_needed": 1,
        "runner_started_at": NOW,
        "last_heartbeat_at": NOW + MINUTE,
        "last_heartbeat": {"phase": "running"},
    }
    whole = {"kind": ComputeJobKind.JOB, "state": ComputeJobState.RUNNING, "cluster": None, "cluster_number": None}
    return SimpleNamespace(**{**whole, **(job or {})}, instances=[SimpleNamespace(**{**row, **machine})])


@pytest.mark.parametrize(
    ("machine", "says"),
    [
        ({"runner_starts": 0, "runner_started_at": None, "last_heartbeat_at": None}, preparing.IMAGE),
        ({"runner_starts_needed": 2}, preparing.IMAGE),  # Krater restarted its container
        ({"last_heartbeat_at": NOW}, preparing.FILES),  # what it said last is of the run before
        ({"last_heartbeat": {"phase": "restoring"}}, preparing.FILES),
        ({}, None),
        ({"last_heartbeat": None}, None),
        ({"is_live": False, "runner_starts": 0}, None),
        ({"state": ComputeInstanceState.PAUSED, "runner_starts": 0}, None),
    ],
)
def test_what_the_machine_does_before_the_command(machine, says) -> None:
    assert preparing.words(None, _job(**machine)) == says


@pytest.mark.parametrize(
    "job", [{"kind": ComputeJobKind.BOX}, {"state": ComputeJobState.QUEUED}, {"state": ComputeJobState.FAILED}]
)
def test_nothing_for_boxes_and_jobs_without_a_machine(job) -> None:
    assert preparing.words(None, _job(job=job, runner_starts=0)) is None


def test_a_ready_machine_waits_for_the_others(monkeypatch) -> None:
    monkeypatch.setattr(clusters, "ready", lambda session, cluster: {1, 3})
    cluster = SimpleNamespace(id=uuid.uuid4(), machines=3, state=ComputeClusterState.STARTING)
    said = preparing.words(None, _job(job={"cluster": cluster, "cluster_number": 1}))
    assert said == "The machine is ready. It waits for the others: 2 of 3 are ready."
    assert preparing.words(None, _job(job={"cluster": cluster, "cluster_number": 2})) is None
    cluster.state = ComputeClusterState.RUNNING
    assert preparing.words(None, _job(job={"cluster": cluster, "cluster_number": 1})) is None
