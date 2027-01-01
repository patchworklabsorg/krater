"""CPU-only jobs on Azure (docs/compute/azure.md): the scheduler with the real `AzureClient` against `FakeAzure`. What a
rental costs, a Spot VM that Azure takes back, a size without capacity, a create Azure can never do, the transfer cap,
and which of several sizes and regions is rented."""

from __future__ import annotations

import base64
import re
from datetime import timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa

from krater.azure.client import AzureClient
from krater.azure.fake import FakeAzure
from krater.azure.prices import SizePrice
from krater.compute import interruptions, offers, runner_api, scheduler
from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeOutbid,
)
from krater.providers import gpus
from krater.services import compute_settings, provider_settings
from krater.services.errors import ValidationFailed
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, RUNNER_SHA, SETTINGS, _events, _instance, _submit

RUN_SETTINGS = SETTINGS.model_copy(update={"compute_mode": "off", "compute_providers": ["azure"]})
D4 = "Standard_D4als_v6@eastus2"
D4_WEST = "Standard_D4als_v6@westus2"
MINUTE = timedelta(minutes=1)


class Prices:
    """Prices a test can move."""

    def __init__(self, **spot: str) -> None:
        self.spot = {"eastus2": spot.get("eastus2", "0.029753"), "westus2": spot.get("westus2", "0.032728")}

    def price(self, size: str, region: str) -> SizePrice | None:
        if size != "Standard_D4als_v6":
            return None
        return SizePrice(Decimal("0.161"), Decimal(self.spot[region]))


@pytest.fixture
def azure() -> FakeAzure:
    return FakeAzure()


@pytest.fixture
def prices() -> Prices:
    return Prices()


@pytest.fixture
def cloud(azure: FakeAzure, prices: Prices, monkeypatch, db_session, admin) -> AzureClient:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["azure"])
    _cap(db_session, admin, 100_000)
    return azure.client(prices=prices)


def _drain(db_session, cloud, azure: FakeAzure, start) -> None:
    """A few more of the scheduler's passes, with Azure finishing in between: its listings clean up what destroyed
    machines left."""
    for minute in range(4):
        azure.settle()
        _run(db_session, cloud, start + minute * MINUTE)
    azure.settle()


def _cap(db_session, admin, cap: int | None) -> None:
    provider_settings.update(
        db_session,
        admin,
        "azure",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=cap,
        reason="Azure charges for data out",
    )


def _cpu(db_session, member, project, **overrides) -> ComputeJob:
    spec = {
        "provider": "azure",
        "on_outbid": ComputeOutbid.MOVE,
        "gpu_names": (),
        "num_gpus": 0,
        "cpu_cores": 4,
        "disk_gb": 20,
    }
    return _submit(db_session, member, project, **(spec | overrides))


def _run(db_session, cloud, now=NOW) -> scheduler.PassResult:
    return scheduler.run_all(
        db_session,
        RUN_SETTINGS,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"azure": cloud},
    )


def _runner_starts(db_session, azure, row, now) -> None:
    script = base64.b64decode(azure.vm(row.provider_instance_id).custom_data).decode()
    token = re.search(r"KRATER_JOB_TOKEN='([^']+)'", script)[1]
    runner_api.start(db_session, runner_api.authenticate(db_session, token), now=now, settings=get_settings())


def _running(db_session, azure, cloud, job, now=NOW) -> ComputeInstance:
    """`job` rents at `now` and runs a minute later."""
    _run(db_session, cloud, now)
    row = _instance(db_session, job)
    azure.settle()
    _runner_starts(db_session, azure, row, now + MINUTE)
    _run(db_session, cloud, now + MINUTE)
    assert job.state is ComputeJobState.RUNNING, job.state_reason
    return row


# -- Renting and what it costs ------------------------------------------------------------------------------------


def test_a_cpu_job_runs_on_the_cheapest_spot_vm_at_azures_exact_price(
    db_session, member, project, azure, cloud
) -> None:
    job = _cpu(db_session, member, project)

    row = _running(db_session, azure, cloud, job)

    assert row.provider_offer_id == D4 and row.gpu_name == gpus.CPU and row.interruptible
    # The Spot price as it is: Azure sets it, so there is no bid margin on top.
    assert row.gpu_microusd == 29_753
    # The 32 GB disk Azure bills ($2.40 a month) and the public IP ($0.005 an hour).
    assert row.disk_microusd == pytest.approx(2_400_000 / 730 + 5_000, rel=0.02)
    vm = azure.vm(row.provider_instance_id)
    assert vm.spot and vm.disk_gb == 32
    assert "price_changed" not in _events(db_session, job)


def test_an_on_demand_job_gets_a_regular_vm(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project, interruptible=False, target_microusd=200_000, max_microusd=200_000)

    row = _running(db_session, azure, cloud, job)

    assert not azure.vm(row.provider_instance_id).spot and row.gpu_microusd == 161_000


def test_the_machine_is_deleted_when_the_job_ends(db_session, member, project, azure, cloud) -> None:
    from krater.services import compute_jobs

    job = _cpu(db_session, member, project)
    row = _running(db_session, azure, cloud, job)

    compute_jobs.cancel_job(db_session, member, job=job, now=NOW + 5 * MINUTE)
    for minute in range(5, 12):
        _run(db_session, cloud, NOW + minute * MINUTE)
    _drain(db_session, cloud, azure, NOW + 12 * MINUTE)

    assert row.state is ComputeInstanceState.DESTROYED and azure.left() == []  # not a disk or an IP left


def test_a_gpu_job_is_refused_at_submit(db_session, member, project, cloud) -> None:
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, provider="azure", on_outbid=ComputeOutbid.MOVE)

    assert refused.value.errors["num_gpus"] == "Azure has no GPUs: choose a CPU-only job, or another provider."


def test_the_spot_price_moves_the_bill_and_ends_the_machine_over_the_jobs_max(
    db_session, member, project, azure, cloud, prices
) -> None:
    job = _cpu(db_session, member, project)
    row = _running(db_session, azure, cloud, job)

    prices.spot = {"eastus2": "0.05", "westus2": "0.2"}
    _run(db_session, cloud, NOW + 2 * MINUTE)
    assert row.gpu_microusd == 50_000 and job.state is ComputeJobState.RUNNING

    prices.spot = {"eastus2": "0.15", "westus2": "0.2"}
    _run(db_session, cloud, NOW + 3 * MINUTE)
    assert row.destroy_reason == scheduler.PRICE_OVER_MAX and job.state is ComputeJobState.QUEUED


# -- Machines Azure takes back or doesn't have ------------------------------------------------------------------------


def test_a_spot_vm_azure_takes_back_moves_the_job_to_another(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)
    row = _running(db_session, azure, cloud, job)

    azure.evict(row.provider_instance_id)
    for minute in range(2, 5):
        _run(db_session, cloud, NOW + minute * MINUTE)
        azure.tick()

    second = _instance(db_session, job)
    assert row.destroy_reason == scheduler.ENDED_BY_PROVIDER and row.state is ComputeInstanceState.DESTROYED
    assert second.attempt == 2 and job.state in (ComputeJobState.STARTING, ComputeJobState.RUNNING)
    azure.settle()
    _runner_starts(db_session, azure, second, NOW + 6 * MINUTE)
    _run(db_session, cloud, NOW + 6 * MINUTE)
    assert job.state is ComputeJobState.RUNNING
    _drain(db_session, cloud, azure, NOW + 7 * MINUTE)
    assert azure.left() == [second.provider_instance_id]  # nothing of the first one is left to bill


def test_a_size_without_capacity_is_left_out_and_the_job_takes_the_next(
    db_session, member, project, azure, cloud
) -> None:
    job = _cpu(db_session, member, project)
    azure.fail_next_deployment("AllocationFailed")  # accepted, and then there is no machine

    _run(db_session, cloud)
    first = _instance(db_session, job)
    azure.settle()
    for minute in range(1, 4):
        _run(db_session, cloud, NOW + minute * MINUTE)

    second = _instance(db_session, job)
    assert (first.provider_offer_id, second.provider_offer_id) == (D4, D4_WEST)
    assert first.destroy_reason == scheduler.UNAVAILABLE and first.state is ComputeInstanceState.DESTROYED
    # An hour later eastus2 is tried again.
    later = _cpu(db_session, member, project, name="later")
    _run(db_session, cloud, NOW + timedelta(minutes=70))
    assert _instance(db_session, later).provider_offer_id == D4


def test_a_used_up_quota_leaves_the_region_out_too(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)
    azure.refuse_next_deployment()

    for minute in range(0, 4):
        _run(db_session, cloud, NOW + minute * MINUTE)

    second = _instance(db_session, job)
    assert [row.provider_offer_id for row in job.instances] == [D4, D4_WEST]
    assert job.instances[0].state is ComputeInstanceState.CREATE_FAILED
    _drain(db_session, cloud, azure, NOW + 4 * MINUTE)
    assert azure.left() == [second.provider_instance_id]


def test_a_quota_found_used_up_later_moves_the_job_on(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)
    azure.fail_next_deployment("OperationNotAllowed", "Operation results in exceeding quota limits of Core.")

    for minute in range(0, 4):
        _run(db_session, cloud, NOW + minute * MINUTE)
        azure.settle()

    assert [row.provider_offer_id for row in job.instances] == [D4, D4_WEST]
    assert job.instances[0].destroy_reason == scheduler.UNAVAILABLE


def test_having_no_capacity_anywhere_never_fails_the_job(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)

    for minute in range(0, 60 * 8, 4):
        azure.fail_next_deployment("ZonalAllocationFailed")
        _run(db_session, cloud, NOW + minute * MINUTE)
        azure.settle()
        assert job.state in (ComputeJobState.QUEUED, ComputeJobState.STARTING), job.state_reason

    assert len(job.instances) > 5


def test_a_create_azure_can_never_do_ends_the_job(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)

    for minute in range(0, 120):
        azure.fail_next_deployment("ImageNotFound")
        _run(db_session, cloud, NOW + minute * MINUTE)
        azure.settle()
        if job.state is ComputeJobState.FAILED:
            break

    assert job.state is ComputeJobState.FAILED and len(job.instances) <= 5
    for minute in range(120, 130):
        _run(db_session, cloud, NOW + minute * MINUTE)
    _drain(db_session, cloud, azure, NOW + 130 * MINUTE)
    assert azure.left() == []


def test_a_plain_vm_has_longer_to_set_itself_up(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)
    _run(db_session, cloud)
    row = _instance(db_session, job)
    azure.settle()

    # It runs from minute 1. The project's 10 minutes, plus 15 for Docker and the job's image.
    for minute in range(1, 25):
        _run(db_session, cloud, NOW + minute * MINUTE)
    assert row.state is ComputeInstanceState.RUNNING and row.destroy_requested_at is None

    for minute in range(25, 30):
        _run(db_session, cloud, NOW + minute * MINUTE)
    assert row.destroy_reason == scheduler.RUNNER_NOT_STARTED


# -- The transfer cap ------------------------------------------------------------------------------------------------


def test_azure_needs_its_own_transfer_cap(db_session, admin, member, project, azure, cloud) -> None:
    _cap(db_session, admin, None)  # the global one: $20 a TB, and data out of Azure costs $87
    job = _cpu(db_session, member, project)

    _run(db_session, cloud)
    assert job.state is ComputeJobState.QUEUED and azure.live() == []

    _cap(db_session, admin, 100_000)
    _run(db_session, cloud, NOW + 5 * MINUTE)
    assert job.state is ComputeJobState.STARTING


# -- Choosing by interruptions ---------------------------------------------------------------------------------------


def _rental(db_session, job, offer_id: str, *, attempt: int, hours: float, taken: bool) -> None:
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=attempt,
            label=f"krater-old-{attempt}",
            provider="azure",
            provider_offer_id=offer_id,
            provider_machine_id=offer_id,
            state=ComputeInstanceState.DESTROYED,
            interruptible=True,
            gpu_name=gpus.CPU,
            gpu_microusd=29_753,
            disk_microusd=8_000,
            running_since=NOW - timedelta(days=2),
            run_seconds=int(hours * 3600),
            destroy_reason=interruptions.TAKEN_BACK if taken else "job finished",
            created_at=NOW - timedelta(days=2),
        )
    )


def test_azures_eviction_rate_decides_between_close_prices(db_session, member, project, azure, cloud) -> None:
    azure.eviction_rates = {("Standard_D4als_v6", "eastus2"): "20+", ("Standard_D4als_v6", "westus2"): "0-5"}
    job = _cpu(db_session, member, project)

    _run(db_session, cloud)

    assert _instance(db_session, job).provider_offer_id == D4_WEST  # 10% dearer, and it lasts


def test_kraters_own_rentals_outweigh_azures_figure(db_session, member, project, azure, cloud) -> None:
    azure.eviction_rates = {("Standard_D4als_v6", "eastus2"): "20+", ("Standard_D4als_v6", "westus2"): "0-5"}
    old = _cpu(db_session, member, project, name="old")
    old.state = ComputeJobState.CANCELLED
    for n in range(20):  # 200 hours in eastus2 without one eviction, and one every two hours in westus2
        _rental(db_session, old, D4, attempt=2 * n + 1, hours=10, taken=False)
        _rental(db_session, old, D4_WEST, attempt=2 * n + 2, hours=2, taken=True)
    db_session.flush()

    seen = interruptions.seen(db_session, "azure", now=NOW)
    assert seen == {D4: (0, 200.0), D4_WEST: (20, 40.0)}
    job = _cpu(db_session, member, project)
    _run(db_session, cloud)

    assert _instance(db_session, job).provider_offer_id == D4


def test_only_the_last_month_counts(db_session, member, project, cloud) -> None:
    old = _cpu(db_session, member, project)
    _rental(db_session, old, D4, attempt=1, hours=1, taken=True)
    db_session.flush()

    assert interruptions.seen(db_session, "azure", now=NOW + timedelta(days=29)) == {}
    assert interruptions.seen(db_session, "azure", now=NOW) == {D4: (1, 1.0)}
    assert interruptions.seen(db_session, "vast", now=NOW) == {}


def test_a_much_cheaper_machine_still_wins(cloud, azure) -> None:
    from krater.providers.types import OfferQuery

    azure.eviction_rates = {("Standard_D4als_v6", "eastus2"): "20+", ("Standard_D4als_v6", "westus2"): "0-5"}
    client = azure.client(prices=Prices(eastus2="0.02", westus2="0.04"))
    found = client.search_offers(OfferQuery(rental_type="bid", num_gpus=0, disk_gb=20))

    chosen = offers.choose(
        found,
        rental_type="bid",
        disk_gb=20,
        margin_percent=None,
        limit_microusd=100_000,
        max_microusd=100_000,
        several_models=False,
    )

    assert chosen.offer.id == D4 and chosen.bid == Decimal("0.02")


def test_a_spot_vm_that_stops_is_not_called_outbid(db_session, member, project, azure, cloud) -> None:
    job = _cpu(db_session, member, project)
    row = _running(db_session, azure, cloud, job)
    runner_api.heartbeat(db_session, row, {}, now=NOW + 2 * MINUTE)
    azure.set_power(row.provider_instance_id, "stopped")

    _run(db_session, cloud, NOW + 3 * MINUTE)

    assert job.state is ComputeJobState.PAUSED and row.interruptible
    assert job.state_reason.startswith("Azure stopped the machine.") and "outbid" not in job.state_reason
    assert row.outbid_count == 0
    paused = db_session.scalars(
        sa.select(ComputeEvent).where(ComputeEvent.job_id == job.id, ComputeEvent.kind == "paused")
    ).one()
    assert paused.payload["cause"] == "provider_stopped"


def test_a_paused_spot_vm_gets_no_bid(db_session, member, project, azure, cloud, monkeypatch) -> None:
    job = _cpu(db_session, member, project)
    row = _running(db_session, azure, cloud, job)
    runner_api.heartbeat(db_session, row, {}, now=NOW + 2 * MINUTE)
    azure.set_power(row.provider_instance_id, "stopped")
    _run(db_session, cloud, NOW + 3 * MINUTE)
    bids: list[str] = []
    monkeypatch.setattr(cloud, "change_bid", lambda instance_id, price: bids.append(instance_id))
    policy = compute_settings.effective_policy(db_session, project)
    assert policy.pause_grace_minutes < policy.move_after_minutes

    _run(db_session, cloud, NOW + (3 + policy.pause_grace_minutes) * MINUTE)

    assert job.state is ComputeJobState.PAUSED and bids == []

    _run(db_session, cloud, NOW + (3 + policy.move_after_minutes) * MINUTE)

    assert row.state is ComputeInstanceState.DESTROYED  # moved on as before
