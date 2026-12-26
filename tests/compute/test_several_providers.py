"""A scheduler run over several providers (`scheduler.run_all`): Vast (FakeVast) and `FakeCloud` enabled together.
Each provider's jobs rent only from it, each pass touches only its own machines, one provider failing or out of
credit holds only itself, and what's kept per account (credit, search quota) is kept per provider."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa

from krater import providers
from krater.compute import reconcile, scheduler, search_quota
from krater.config import get_settings
from krater.lambda_cloud.fake import FakeLambda
from krater.models import (
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
    ComputeOutbid,
)
from krater.providers import Phase
from krater.providers.testing import FakeCloud, cloud_offer, register_fake_cloud
from krater.providers.types import SearchQuota
from krater.services import compute_halt, compute_watch, provider_settings
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, RUNNER_SHA, SETTINGS, _instance, _submit

RUN_SETTINGS = SETTINGS.model_copy(update={"compute_mode": "off", "compute_providers": ["vast", "cloud"]})


@pytest.fixture
def cloud(monkeypatch) -> FakeCloud:
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    register_fake_cloud()
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    return FakeCloud()


def _run(db_session, client, cloud, now=NOW, settings=RUN_SETTINGS) -> scheduler.PassResult:
    return scheduler.run_all(
        db_session,
        settings,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"vast": client, "cloud": cloud},
    )


def _on_cloud(db_session, member, project, **overrides):  # noqa: F811
    return _submit(db_session, member, project, provider="cloud", on_outbid=ComputeOutbid.MOVE, **overrides)


def _on_vast(db_session, member, project, **overrides):  # noqa: F811
    return _submit(db_session, member, project, provider="vast", **overrides)


def _events(db_session, job) -> list[ComputeEvent]:
    return list(db_session.scalars(sa.select(ComputeEvent).where(ComputeEvent.job_id == job.id)))


def _cloud_running(db_session, cloud, job, now):
    """The cloud machine of `job` runs, as the next pass sees it."""
    row = _instance(db_session, job)
    cloud.set_phase(row.provider_instance_id, Phase.RUNNING)
    return row


# -- Renting ---------------------------------------------------------------------------------------------------


def test_each_providers_jobs_rent_only_from_it(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)

    result = _run(db_session, client, cloud)

    vast_row, cloud_row = _instance(db_session, on_vast), _instance(db_session, on_cloud)
    assert (vast_row.provider, cloud_row.provider) == ("vast", "cloud")
    assert vast_row.provider_instance_id in fake.instances
    assert list(cloud.instances) == [cloud_row.provider_instance_id]
    assert cloud_row.provider_offer_id == "c-1" and cloud_row.provider_machine_id == "size-c-1"
    assert sorted(result.rented) == sorted([vast_row.label, cloud_row.label])
    assert all(q.gpu_names == ("RTX 3060",) for q in cloud.queries)


def test_a_pass_never_touches_the_other_providers_machines(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    on_cloud = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    row = _cloud_running(db_session, cloud, on_cloud, NOW)

    # Vast lists nothing of the cloud's, and the cloud nothing of Vast's: neither is swept or lost.
    result = _run(db_session, client, cloud, NOW + timedelta(minutes=1))

    assert result.swept == [] and result.destroyed == []
    assert row.state is ComputeInstanceState.RUNNING and on_cloud.state is ComputeJobState.RUNNING


def test_one_provider_down_doesnt_stop_the_other(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)
    cloud.failing.add("list_instances")

    result = _run(db_session, client, cloud)

    assert on_vast.state is ComputeJobState.STARTING
    assert result.errors == 1 and result.problems[0].startswith("Fake Cloud: listing its machines")
    # Nothing new is rented where Krater can't see what it already rents.
    assert on_cloud.state is ComputeJobState.QUEUED
    assert on_cloud.state_reason == "Waiting: Fake Cloud isn't answering right now. Krater keeps trying."


def test_a_provider_whose_client_cant_be_made_doesnt_stop_the_others(
    db_session,
    member,  # noqa: F811
    project,  # noqa: F811
    client,  # noqa: F811
    fake,  # noqa: F811
    cloud,
    monkeypatch,
) -> None:
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)

    def broken(settings):
        raise RuntimeError("its private config can't be read")

    for name, make in {"vast": lambda settings: client, "cloud": broken}.items():
        monkeypatch.setitem(providers._REGISTRY, name, dataclasses.replace(providers.registered()[name], client=make))
    result = scheduler.run_all(
        db_session, RUN_SETTINGS, now=NOW, runner_sha256=RUNNER_SHA, weave_client=current_weave[0]
    )

    assert on_vast.state is ComputeJobState.STARTING
    assert on_cloud.state is ComputeJobState.QUEUED
    assert result.errors == 1 and result.problems[0].startswith("Fake Cloud: connecting to it")


def test_a_job_whose_provider_is_off_waits_and_says_so(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    on_cloud = _on_cloud(db_session, member, project)

    vast_only = RUN_SETTINGS.model_copy(update={"compute_providers": ["vast"]})
    _run(db_session, client, cloud, settings=vast_only)

    assert on_cloud.state is ComputeJobState.QUEUED
    assert on_cloud.state_reason == "Waiting: Krater Compute isn't running on Fake Cloud right now."
    assert cloud.instances == {}


def test_a_provider_without_a_client_is_skipped(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)

    scheduler.run_all(
        db_session,
        RUN_SETTINGS,
        now=NOW,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"vast": client, "cloud": None},
    )

    assert on_vast.state is ComputeJobState.STARTING
    assert "isn't running on Fake Cloud" in on_cloud.state_reason


# -- Halts ---------------------------------------------------------------------------------------------------


def test_a_stopped_provider_stops_only_its_own(db_session, admin, member, project, client, fake, cloud) -> None:  # noqa: F811
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    cloud_row = _cloud_running(db_session, cloud, on_cloud, NOW)
    _run(db_session, client, cloud, NOW + timedelta(minutes=1))

    provider_settings.pause(
        db_session, admin, "cloud", reason="Odd bills", now=NOW + timedelta(minutes=2), mode=compute_halt.STOP_EMERGENCY
    )
    queued_vast = _on_vast(db_session, member, project, name="later")
    _run(db_session, client, cloud, NOW + timedelta(minutes=3))

    assert cloud_row.state is ComputeInstanceState.DESTROYED and cloud.instances == {}
    assert on_cloud.state is ComputeJobState.QUEUED and "stopped Krater Compute on Fake Cloud" in on_cloud.state_reason
    assert on_vast.state is ComputeJobState.STARTING and _instance(db_session, on_vast).is_live
    assert queued_vast.state is ComputeJobState.STARTING
    # A provider's own stop isn't the global halt.
    assert compute_halt.current(db_session) is None


def test_a_providers_stop_doesnt_use_up_the_max_wait(db_session, admin, member, project, client, fake, cloud) -> None:  # noqa: F811
    job = _on_cloud(db_session, member, project, max_wait_minutes=30, on_max_wait=ComputeEscalation.CANCEL)
    provider_settings.pause(db_session, admin, "cloud", reason="Odd bills", now=NOW)
    for minutes in (1, 90):
        _run(db_session, client, cloud, NOW + timedelta(minutes=minutes))
    assert job.state is ComputeJobState.QUEUED

    provider_settings.resume(db_session, admin, "cloud", reason="Fine again", now=NOW + timedelta(minutes=90))
    _run(db_session, client, cloud, NOW + timedelta(minutes=91))
    assert job.state is ComputeJobState.STARTING and job.held_since is None


def test_time_held_twice_is_given_back_once(db_session, admin, member, project, client, fake, cloud) -> None:  # noqa: F811
    at = lambda minutes: NOW + timedelta(minutes=minutes)  # noqa: E731
    job = _on_cloud(db_session, member, project)
    queued = job.queued_at
    provider_settings.pause(db_session, admin, "cloud", reason="Odd bills", now=at(10))
    _run(db_session, client, cloud, at(10))
    compute_halt.pause(db_session, admin, reason="Everything", now=at(20))
    _run(db_session, client, cloud, at(20))
    compute_halt.resume(db_session, admin, reason="Fine", now=at(50))
    _run(db_session, client, cloud, at(50))
    provider_settings.resume(db_session, admin, "cloud", reason="Fine", now=at(60))
    _run(db_session, client, cloud, at(60))

    assert job.queued_at == queued + timedelta(minutes=50)


def test_the_global_stop_holds_every_provider(db_session, admin, member, project, client, fake, cloud) -> None:  # noqa: F811
    compute_halt.pause(db_session, admin, reason="Everything", now=NOW - timedelta(minutes=1))
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)

    _run(db_session, client, cloud)

    assert on_vast.state is ComputeJobState.QUEUED and on_cloud.state is ComputeJobState.QUEUED
    assert on_vast.state_reason == on_cloud.state_reason and on_vast.state_reason.startswith("Waiting:")
    assert fake.instances == {} and cloud.instances == {}


def test_each_providers_stop_mode_is_its_own(db_session, admin, client, cloud) -> None:  # noqa: F811
    provider_settings.pause(db_session, admin, "cloud", reason="Now", now=NOW, mode=compute_halt.STOP_EMERGENCY)
    assert not compute_halt.saves_first(db_session, provider="cloud")
    assert compute_halt.saves_first(db_session, provider="vast")


# -- What the provider says about a machine ---------------------------------------------------------------------


def test_a_machine_the_provider_ended_is_cleaned_up_and_the_job_requeued(
    db_session, member, project, client, fake, cloud
) -> None:  # noqa: F811
    job = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    row = _cloud_running(db_session, cloud, job, NOW)
    _run(db_session, client, cloud, NOW + timedelta(minutes=1))

    cloud.set_phase(row.provider_instance_id, Phase.GONE, status_msg="Spot VM evicted")
    _run(db_session, client, cloud, NOW + timedelta(minutes=2))

    assert row.state is ComputeInstanceState.DESTROYED and row.destroy_reason == scheduler.ENDED_BY_PROVIDER
    assert job.state in (ComputeJobState.QUEUED, ComputeJobState.STARTING)
    events = _events(db_session, job)
    assert "gone" in [e.kind for e in events] and any("Spot VM evicted" in e.message for e in events)


def test_a_moving_price_is_billed_and_over_the_max_the_job_moves(
    db_session, member, project, client, fake, cloud
) -> None:  # noqa: F811
    job = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    row = _cloud_running(db_session, cloud, job, NOW)
    _run(db_session, client, cloud, NOW + timedelta(minutes=1))
    first_rate = row.gpu_microusd

    cloud.set_price(row.provider_instance_id, "0.04")
    _run(db_session, client, cloud, NOW + timedelta(minutes=2))
    assert row.gpu_microusd == 40_000 != first_rate and row.state is ComputeInstanceState.RUNNING

    cloud.set_price(row.provider_instance_id, "0.20")  # over the job's $0.10/h max
    _run(db_session, client, cloud, NOW + timedelta(minutes=3))
    assert row.state is ComputeInstanceState.DESTROYED and row.destroy_reason == scheduler.PRICE_OVER_MAX
    assert "over the job's max" in (job.state_reason or "") or job.state is ComputeJobState.STARTING
    assert [e.kind for e in _events(db_session, job)].count("price_changed") == 2


# -- Bans -----------------------------------------------------------------------------------------------------


def _fail_on_host(db_session, row, reason, *, at):
    row.state = ComputeInstanceState.DESTROYED
    row.destroy_reason = reason
    row.destroy_requested_at = at
    db_session.flush()


def test_a_cloud_size_that_failed_isnt_banned(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    first = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    _fail_on_host(db_session, _instance(db_session, first), scheduler.HOST_FAILED, at=NOW)
    cloud.instances.clear()
    second = _on_cloud(db_session, member, project, name="second")

    _run(db_session, client, cloud, NOW + timedelta(minutes=1))

    # The same size is another machine on a cloud: the next job rents it.
    assert _instance(db_session, second).provider_offer_id == "c-1"


@pytest.fixture
def lambda_job(db_session, member, project, client, monkeypatch):  # noqa: F811
    """A job on Lambda, its cloud, and `run(first, last, status)`: a pass each minute, with each new machine getting
    `status`."""
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda"])
    settings = RUN_SETTINGS.model_copy(update={"compute_providers": ["vast", "lambda"]})
    lambda_cloud = FakeLambda()
    price = {"target_microusd": 5_000_000, "max_microusd": 5_000_000}
    job = _submit(db_session, member, project, provider="lambda", gpu_names=("A10",), interruptible=False, **price)

    def run(first: int, last: int, status: str = "active") -> None:
        for minute in range(first, last):
            scheduler.run_all(
                db_session,
                settings,
                now=NOW + timedelta(minutes=minute),
                runner_sha256=RUNNER_SHA,
                weave_client=current_weave[0],
                clients={"vast": client, "lambda": lambda_cloud.client()},
            )
            for machine in lambda_cloud.instances.values():
                if machine.status == "booting":
                    machine.status = status
            lambda_cloud.settle()
        db_session.refresh(job)

    return job, lambda_cloud, run


@pytest.mark.parametrize(
    ("status", "minutes", "reason", "says"),
    [
        ("active", 100, scheduler.RUNNER_NOT_STARTED, "Krater's runner didn't start"),
        ("unhealthy", 40, scheduler.HOST_FAILED, "couldn't start the container"),
    ],
)
def test_a_job_that_never_starts_on_lambda_fails_after_three_machines(
    lambda_job, status, minutes, reason, says
) -> None:
    job, _, run = lambda_job
    run(0, minutes, status)  # time for more machines than it may have
    assert [row.destroy_reason for row in job.instances] == [reason] * scheduler.MAX_HOST_FAILURES
    assert job.state is ComputeJobState.FAILED and says in job.state_reason


def test_a_lambda_machine_whose_runner_started_isnt_one_that_never_did(db_session, lambda_job) -> None:
    job, lambda_cloud, run = lambda_job
    minute = 0
    while len(job.instances) < 3 or job.instances[-1].state is not ComputeInstanceState.RUNNING:
        run(minute, minute + 1)
        minute += 1
    assert [row.destroy_reason for row in job.instances[:2]] == [scheduler.RUNNER_NOT_STARTED] * 2
    trained = job.instances[-1]
    trained.runner_starts = 1
    trained.runner_started_at = trained.last_heartbeat_at = NOW + timedelta(minutes=minute)
    db_session.commit()

    lambda_cloud.set_status(trained.provider_instance_id, "booting")  # Lambda restarts it, and its runner stays silent
    run(minute, minute + 13)
    assert trained.destroy_reason == scheduler.RUNNER_NOT_STARTED
    assert job.state in (ComputeJobState.QUEUED, ComputeJobState.STARTING, ComputeJobState.RUNNING)

    run(minute + 13, minute + 120)  # and three more in a row that never start end it
    assert len(job.instances) == 3 + scheduler.MAX_HOST_FAILURES and job.state is ComputeJobState.FAILED


def test_on_vast_one_host_still_counts_once(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    job = _on_vast(db_session, member, project, target_microusd=100_000)
    for minute in range(3):  # three rentals, and by hand on one host: Krater doesn't rent it twice for a job
        now = NOW + timedelta(minutes=10 * minute)
        _run(db_session, client, cloud, now=now)
        row = _instance(db_session, job)
        fake.set_status(row.provider_instance_id, "exited")
        _run(db_session, client, cloud, now=now + timedelta(minutes=6))
        db_session.refresh(row)
        assert row.destroy_reason == scheduler.HOST_FAILED
        row.provider_machine_id = "501"
        db_session.commit()
        db_session.refresh(job)
    assert job.state is not ComputeJobState.FAILED


def test_an_offer_the_cloud_cant_start_is_kept_out_a_while(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    cloud.offers = [cloud_offer("c-1"), cloud_offer("c-2", spot="0.035")]
    cloud.unavailable.add("c-1")
    job = _on_cloud(db_session, member, project)

    _run(db_session, client, cloud)
    _run(db_session, client, cloud, NOW + timedelta(minutes=1))

    rows = list(db_session.scalars(sa.select(ComputeInstance).where(ComputeInstance.job_id == job.id)))
    assert [r.provider_offer_id for r in rows if r.destroy_reason == scheduler.UNAVAILABLE] == ["c-1"]
    assert _instance(db_session, job).provider_offer_id == "c-2"


# -- Credit and quota per provider --------------------------------------------------------------------------


def test_one_provider_out_of_credit_holds_only_its_own_queue(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    compute_watch.record_credit(db_session, "vast", Decimal("50"), now=NOW - timedelta(minutes=10))
    compute_watch.record_credit(db_session, "cloud", Decimal("0"), now=NOW - timedelta(minutes=1))
    cloud.credit = Decimal("0")
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)

    _run(db_session, client, cloud)

    assert on_cloud.state is ComputeJobState.QUEUED and "Fake Cloud account is out of credit" in on_cloud.state_reason
    assert on_vast.state is ComputeJobState.STARTING
    # The cloud's newer reading doesn't hide Vast's.
    assert compute_watch.latest_credit(db_session, "vast").credit_microusd == 50_000_000
    assert compute_watch.latest_credit(db_session, "cloud").credit_microusd == 0


def test_search_quota_is_kept_per_provider(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    reset = NOW + timedelta(hours=12)
    cloud.search_quota = SearchQuota(limit=100, remaining=90, reset_at=reset)
    _on_vast(db_session, member, project)

    _run(db_session, client, cloud)

    assert search_quota.latest(db_session, "cloud").remaining_rows == 90
    vast_quota = search_quota.latest(db_session, "vast")
    assert vast_quota is None or vast_quota.limit_rows != 100


def test_reconcile_reads_only_its_providers_machines(db_session, member, project, client, fake, cloud) -> None:  # noqa: F811
    job = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    row = _cloud_running(db_session, cloud, job, NOW)
    _run(db_session, client, cloud, NOW + timedelta(minutes=1))
    cloud.add_charge(row.provider_instance_id, "0.25")

    reconcile.run(db_session, client, RUN_SETTINGS, now=NOW + timedelta(minutes=5), provider="vast")
    assert row.charged_microusd is None  # Vast's charges don't cover the cloud's machine

    reconcile.run(db_session, cloud, RUN_SETTINGS, now=NOW + timedelta(minutes=6), provider="cloud")
    assert row.charged_microusd == 250_000


def test_a_provider_that_sets_its_own_spot_price_is_counted_at_it_with_no_bid_margin(
    db_session, member, project, client, fake, cloud
) -> None:  # noqa: F811
    on_cloud = _on_cloud(db_session, member, project)

    _run(db_session, client, cloud)

    # The cloud's spot price is $0.03/h. Krater bids nowhere there, so the policy's bid margin doesn't apply.
    assert _instance(db_session, on_cloud).gpu_microusd == 30_000
