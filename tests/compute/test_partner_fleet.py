"""One project's independent jobs on every machine of a site at once: fifteen machines with two GPUs each."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from krater.models import ComputeJob, ComputeJobState
from krater.services import compute_settings
from tests.compute.test_partner_provider import NOW, RUN_SETTINGS, _instance, _job, _run, partner  # noqa: F401
from tests.partner.support import RATE, poll, report

MACHINES = 15


def _fleet(db_session, sites, now=NOW) -> dict[str, dict]:
    return {f"m-{n}": poll(db_session, sites, now, machine=f"m-{n}") for n in range(MACHINES)}


def _jobs(db_session, member, project, **spec) -> list[ComputeJob]:
    return [
        _job(db_session, member, project, name=f"shard-{n}", num_gpus=2, max_microusd=600_000, **spec)
        for n in range(MACHINES)
    ]


def _allow(db_session, admin, project, machines: int) -> None:
    compute_settings.set_project_overrides(
        db_session, admin, project=project, overrides={"max_machines": machines}, reason="One job per machine."
    )


def _states(jobs) -> Counter:
    return Counter(job.state for job in jobs)


def _waiting(jobs) -> list[str]:
    """Why the queued ones wait. Which jobs start first isn't fixed: they were all submitted at the same moment."""
    return [job.state_reason for job in jobs if job.state is ComputeJobState.QUEUED]


def test_fifteen_jobs_start_in_one_pass_one_per_machine_once_the_project_may(
    db_session,
    member,
    admin,
    project,
    partner,  # noqa: F811
) -> None:
    sites, clock, client = partner
    _fleet(db_session, sites)
    jobs = _jobs(db_session, member, project, target_microusd=600_000, max_runtime_minutes=60)

    _run(db_session, client, NOW)
    # The default is 4 machines at once for a project; the rest wait, and say why.
    assert _states(jobs) == {ComputeJobState.STARTING: 4, ComputeJobState.QUEUED: 11}
    assert all("4 machines at once, its limit" in reason for reason in _waiting(jobs))

    _allow(db_session, admin, project, MACHINES)
    _run(db_session, client, NOW + timedelta(minutes=1))

    assert _states(jobs) == {ComputeJobState.STARTING: MACHINES}
    assert len({_instance(db_session, job).provider_machine_id for job in jobs}) == MACHINES
    # Each holds an hour of its machine: the price is the machine's, not each GPU's.
    assert {job.hold_cents for job in jobs} == {RATE // 10_000}
    given = _fleet(db_session, sites, NOW + timedelta(minutes=1, seconds=30))
    assert all([job["gpu_indexes"] for job in answer["jobs"]] == [[0, 1]] for answer in given.values())

    for name, answer in given.items():
        poll(db_session, sites, NOW + timedelta(minutes=2), machine=name, jobs=report(answer, "running"))
    _run(db_session, client, NOW + timedelta(minutes=2))
    assert _states(jobs) == {ComputeJobState.RUNNING: MACHINES}


def test_jobs_wait_for_budget_when_the_others_hold_all_of_it(
    db_session,
    member,
    admin,
    project,
    partner,  # noqa: F811
) -> None:
    sites, clock, client = partner
    _fleet(db_session, sites)
    _allow(db_session, admin, project, MACHINES)
    # The project has $100. Fourteen days of a machine at $0.15/h is $50.40, so two jobs hold all of it.
    jobs = _jobs(db_session, member, project, target_microusd=600_000, max_runtime_minutes=14 * 24 * 60)

    _run(db_session, client, NOW)

    assert _states(jobs) == {ComputeJobState.STARTING: 2, ComputeJobState.QUEUED: 13}
    assert all("Waiting for budget" in reason for reason in _waiting(jobs))
