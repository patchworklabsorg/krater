"""Per-provider settings and the price multiplier (`krater.services.provider_settings`, `krater.providers.pricing`).

Vast takes bids, so the service keeps it at 1.00x; these tests set a multiplier on its row directly to drive the
scheduler with FakeVast, as a provider without bids would be."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
import sqlalchemy as sa

from krater import providers
from krater.compute import offers, reconcile, spend
from krater.models import (
    AuditEvent,
    ComputeInstanceState,
    ComputeJobState,
    ComputeProviderSettings,
    ComputeSettings,
    SpendSnapshot,
    SpendSource,
)
from krater.providers import pricing
from krater.services import compute_halt, live_prices, provider_settings
from krater.services.errors import NotAllowed, ValidationFailed
from krater.vast import FakeVast, Offer
from krater.vast.fake import _offer
from tests.compute.test_scheduler import NOW, SETTINGS, _beat, _instance, _pass, _runner_starts, _submit
from tests.services.test_live_prices import _checked, _market, _shape

# Offer 1001 on demand at 32 GB: $0.060/h + $0.20 per GB-month of disk. At 0.2x: $0.012 + $0.04 per GB-month.
DISK_02X = pricing.multiply_usd(Decimal("0.20"), 2000) * 32 / 730


def _multiplier(db_session, bp: int, **fields) -> None:
    row = db_session.get(ComputeProviderSettings, "vast") or ComputeProviderSettings(provider="vast")
    row.price_multiplier_bp = bp
    for name, value in fields.items():
        setattr(row, name, value)
    db_session.add(row)
    db_session.flush()


def _offer_1001() -> Offer:
    return Offer.from_json(
        _offer(1001, 501, "RTX 3060", dph_base=0.060, min_bid=0.050, storage_cost=0.20, gpu_ram_mb=12288)
    )


# -- budget_offer -------------------------------------------------------------------------------------------


def test_budget_offer_multiplies_every_price() -> None:
    offer = replace(_offer_1001(), fixed_hourly=Decimal("0.005"))
    cheap = pricing.budget_offer(offer, 2000)

    assert cheap.on_demand_price == Decimal("0.012")
    assert cheap.interruptible_price == Decimal("0.010")
    assert cheap.disk_price_gb_month == Decimal("0.04")
    assert cheap.transfer_in_microusd_per_gb == 400  # $0.002 per GB
    assert cheap.transfer_out_microusd_per_gb == 400
    assert cheap.fixed_hourly == Decimal("0.001")
    # Vast's own fields stay what Vast said.
    assert cheap.dph_base == Decimal("0.06")


def test_budget_offer_at_one_is_the_offer_itself() -> None:
    offer = _offer_1001()
    assert pricing.budget_offer(offer, 10_000) is offer


def test_rounding_is_half_up_and_never_to_zero() -> None:
    assert pricing.multiply_microusd(5, 1000) == 1  # 0.5 rounds up
    assert pricing.multiply_microusd(4, 1000) == 1  # 0.4 would be 0: a price is never free
    assert pricing.multiply_microusd(0, 1000) == 0
    assert pricing.multiply_microusd(15, 1000) == 2  # 1.5 -> 2
    assert pricing.multiply_usd(Decimal("0.0000004"), 1000) == Decimal("0.000001")
    assert pricing.multiply_usd(Decimal("0.0000025"), 2000) == Decimal("0.000001")  # 0.5 micro-dollars, up
    assert pricing.list_microusd(12_000, 2000) == 60_000
    # A limit sent to the provider rounds up, so the search never drops an offer within it once multiplied.
    assert pricing.list_ceiling(20_000, 2000) == 100_000
    assert pricing.list_ceiling(20_001, 3000) == 66_670
    assert pricing.list_ceiling(20_000, 10_000) == 20_000


# -- The service -----------------------------------------------------------------------------------------


def test_defaults_without_a_row(db_session) -> None:
    own = provider_settings.get(db_session, "vast")
    assert own.price_multiplier_bp == 10_000 and own.transfer_cap_microusd_per_gb is None and not own.paused


@pytest.fixture
def no_bids(monkeypatch):
    """Vast without bids, so the service lets its multiplier move."""
    vast = providers.registered()["vast"]
    monkeypatch.setitem(
        providers._REGISTRY,
        "vast",
        replace(
            vast,
            capabilities=replace(vast.capabilities, bids=False, outbid_pauses=False),
        ),
    )


def test_an_admin_sets_a_multiplier_with_a_reason(db_session, admin, no_bids) -> None:  # noqa: F811
    provider_settings.update(
        db_session, admin, "vast", price_multiplier_bp=2000, transfer_cap_microusd_per_gb=50_000, reason="Free credits"
    )

    own = provider_settings.get(db_session, "vast")
    assert own.price_multiplier_bp == 2000 and own.transfer_cap_microusd_per_gb == 50_000
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == provider_settings.AUDIT_UPDATE)).one()
    assert event.payload["after"] == {"price_multiplier_bp": 2000, "transfer_cap": 50_000}
    assert event.reason == "Free credits"
    assert provider_settings.multiplier_text(own, "Azure") == "Azure prices are counted at 0.2× of Azure's own price."


@pytest.mark.parametrize("bp", [99, 100_001])
def test_a_multiplier_out_of_bounds_is_refused(db_session, admin, no_bids, bp) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.update(
            db_session, admin, "vast", price_multiplier_bp=bp, transfer_cap_microusd_per_gb=None, reason="x"
        )
    assert "price_multiplier" in refused.value.errors


def test_a_blank_reason_is_refused(db_session, admin, no_bids) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.update(
            db_session, admin, "vast", price_multiplier_bp=2000, transfer_cap_microusd_per_gb=None, reason="  "
        )
    assert "reason" in refused.value.errors


def test_only_an_admin_may(db_session, member, no_bids) -> None:  # noqa: F811
    with pytest.raises(NotAllowed):
        provider_settings.update(
            db_session, member, "vast", price_multiplier_bp=2000, transfer_cap_microusd_per_gb=None, reason="x"
        )


def test_a_provider_that_takes_bids_stays_at_one(db_session, admin) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.update(
            db_session, admin, "vast", price_multiplier_bp=2000, transfer_cap_microusd_per_gb=None, reason="x"
        )
    assert "bids" in refused.value.errors["price_multiplier"]


@pytest.mark.parametrize(("text", "bp"), [("0.2", 2000), ("1", 10_000), ("10", 100_000), ("0.01", 100)])
def test_multipliers_parse_as_admins_type_them(text, bp) -> None:
    assert provider_settings.parse_multiplier(text) == bp
    assert provider_settings.format_multiplier(bp) == text


@pytest.mark.parametrize("text", ["", "x", "0.009", "10.5", "0.00005"])
def test_bad_multipliers_are_refused(text) -> None:
    with pytest.raises(ValidationFailed):
        provider_settings.parse_multiplier(text)


# -- The scheduler -------------------------------------------------------------------------------------------


def _on_demand(db_session, member, project, **overrides):  # noqa: F811
    return _submit(
        db_session,
        member,
        project,
        interruptible=False,
        target_microusd=20_000,
        max_microusd=30_000,
        **overrides,
    )


def test_at_one_a_job_under_the_list_price_waits(db_session, member, project, client) -> None:  # noqa: F811
    job = _on_demand(db_session, member, project)
    _pass(db_session, client)
    assert job.state is ComputeJobState.QUEUED


def test_at_a_fifth_it_rents_at_the_multiplied_price(db_session, member, project, client, fake) -> None:  # noqa: F811
    _multiplier(db_session, 2000)
    job = _on_demand(db_session, member, project)

    _pass(db_session, client)

    row = _instance(db_session, job)
    assert job.state is ComputeJobState.STARTING
    assert row.provider_offer_id == "1001"
    assert row.price_multiplier_bp == 2000
    assert row.gpu_microusd == 12_000  # $0.060 x 0.2
    assert row.disk_microusd == round(DISK_02X * 1_000_000)
    assert row.transfer_in_microusd_per_gb == 400
    # The provider was asked for the machine at its own price: no bid on demand.
    assert fake.instances[row.provider_instance_id]["is_bid"] is False


def test_a_later_change_keeps_the_running_machines_rate(db_session, member, project, client, fake) -> None:  # noqa: F811
    _multiplier(db_session, 2000)
    job = _on_demand(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=1))
    _runner_starts(db_session, fake, row, NOW + timedelta(minutes=1))

    _multiplier(db_session, 10_000)
    _beat(db_session, row, NOW + timedelta(minutes=60))
    _pass(db_session, client, NOW + timedelta(minutes=61))

    assert row.price_multiplier_bp == 2000 and row.gpu_microusd == 12_000
    assert row.state is ComputeInstanceState.RUNNING
    # About an hour of the multiplied rate: under a fifth of the list price's 68,767 an hour, give or take a minute.
    assert 13_000 < row.accrued_microusd < 14_500
    assert spend.list_microusd(row) == pricing.list_microusd(row.accrued_microusd, 2000)
    assert 65_000 < spend.list_microusd(row) < 72_500


def test_the_org_cap_counts_list_cost(db_session, member, project, client, fake) -> None:  # noqa: F811
    settings = db_session.get(ComputeSettings, 1)
    settings.org_daily_cap_cents = 500
    # $2 of budget spend today, which was $10 at the providers' own prices.
    db_session.add(
        SpendSnapshot(
            project_id=project.id,
            estimated_spend_cents=200,
            list_spend_cents=1000,
            source=SpendSource.VAST_ESTIMATE,
            taken_at=NOW - timedelta(minutes=5),
        )
    )
    db_session.flush()

    assert compute_halt.halt_reason(db_session, NOW).startswith("Krater has reached its daily spending cap")
    assert compute_halt.spend_since(db_session, None) == {project.id: 200}


def test_snapshots_keep_the_list_cost_where_it_differs(db_session, member, project, client, fake) -> None:  # noqa: F811
    _multiplier(db_session, 2000)
    job = _on_demand(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    row.accrued_microusd = 20_000  # 2 cents of budget, 10 of Vast's own
    db_session.flush()
    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=1))

    latest = db_session.scalars(
        sa.select(SpendSnapshot).where(SpendSnapshot.project_id == project.id).order_by(SpendSnapshot.taken_at.desc())
    ).first()
    assert (latest.estimated_spend_cents, latest.list_spend_cents) == (2, 10)


def test_the_org_caps_dont_count_a_provider_that_bills_nothing(
    db_session,
    member,
    project,
    client,
    fake,
    monkeypatch,  # noqa: F811
) -> None:
    _multiplier(db_session, 2000)
    job = _on_demand(db_session, member, project)
    _pass(db_session, client)
    db_session.get(ComputeSettings, 1).org_daily_cap_cents = 500
    _instance(db_session, job).accrued_microusd = 6_000_000
    db_session.flush()
    free = ["vast"]
    monkeypatch.setattr(providers, "unbilled", lambda: free)
    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=1))

    assert compute_halt.halt_reason(db_session, NOW + timedelta(minutes=2)) is None
    assert compute_halt.spend_since(db_session, None) == {project.id: 600}  # its own budget still pays

    free.clear()
    _instance(db_session, job).accrued_microusd = 6_100_000
    db_session.flush()
    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=3))
    assert compute_halt.halt_reason(db_session, NOW + timedelta(minutes=4)) is not None


def test_the_credit_reserve_counts_list_cost(db_session, member, project, client, fake) -> None:  # noqa: F811
    from krater.services import compute_watch

    settings = db_session.get(ComputeSettings, 1)
    settings.credit_reserve_hours = 10
    _multiplier(db_session, 2000)
    # $0.50 covers 10 hours of $0.0138 (the multiplied price) but not of $0.0688 (Vast's own).
    compute_watch.record_credit(db_session, "vast", Decimal("0.50"), now=NOW - timedelta(minutes=1))
    job = _on_demand(db_session, member, project)

    _pass(db_session, client)

    assert job.state is ComputeJobState.QUEUED
    assert "wouldn't cover 10 hours" in job.state_reason


def test_reconcile_multiplies_the_providers_charge(db_session, member, project, client, fake) -> None:  # noqa: F811
    _multiplier(db_session, 2000)
    job = _on_demand(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=4))
    _runner_starts(db_session, fake, row, NOW + timedelta(minutes=4))
    _beat(db_session, row, NOW + timedelta(minutes=63))
    _pass(db_session, client, NOW + timedelta(minutes=64))
    fake.add_charge(row.provider_instance_id, gpu="0.080", disk="0.010")  # $0.09 of Vast's own

    reconcile.run(db_session, client, SETTINGS, now=NOW + timedelta(minutes=65))

    assert row.charged_microusd == 90_000  # what Vast charged
    assert row.accrued_microusd == 18_000  # what the budget pays: 0.2 of it


# -- Transfer caps --------------------------------------------------------------------------------------------


def _pricey_transfer() -> FakeVast:
    # One host, at $30 per TB each way: over the global $20/TB cap.
    return FakeVast(
        offers=[
            _offer(
                7001, 71, "RTX 3060", dph_base=0.06, min_bid=0.05, storage_cost=0.2, gpu_ram_mb=12288,
                inet_up_cost=0.03, inet_down_cost=0.03,
            )
        ]
    )  # fmt: skip


def test_a_providers_own_cap_admits_what_the_global_cap_refuses(db_session, member, project) -> None:  # noqa: F811
    fake = _pricey_transfer()
    client = fake.client()
    job = _submit(db_session, member, project)
    _pass(db_session, client)
    assert job.state is ComputeJobState.QUEUED

    _multiplier(db_session, 10_000, transfer_cap_microusd_per_gb=40_000)
    _pass(db_session, client, NOW + timedelta(minutes=5))
    assert job.state is ComputeJobState.STARTING
    assert fake.search_bodies[-1]["inet_up_cost"] == {"lte": 0.04}


def test_a_blank_own_cap_uses_the_global_one(db_session, member, project) -> None:  # noqa: F811
    _multiplier(db_session, 10_000, transfer_cap_microusd_per_gb=None)
    fake = _pricey_transfer()
    job = _submit(db_session, member, project)
    _pass(db_session, fake.client())
    assert job.state is ComputeJobState.QUEUED
    assert fake.search_bodies[-1]["inet_up_cost"] == {"lte": 0.02}
    assert provider_settings.transfer_cap(db_session, "vast", 20_000) == 20_000


def test_the_cap_compares_the_multiplied_price() -> None:
    offer = pricing.budget_offer(_offer_1001(), 2000)
    assert offers.within_transfer_cap(offer, 400)
    assert not offers.within_transfer_cap(_offer_1001(), 400)


# -- Per-provider stop switch -----------------------------------------------------------------------------------


def test_a_stopped_provider_rents_nothing(db_session, admin, member, project, client, fake) -> None:  # noqa: F811
    provider_settings.pause(db_session, admin, "vast", reason="Vast is misbehaving", now=NOW - timedelta(minutes=1))
    job = _submit(db_session, member, project)

    _pass(db_session, client)

    assert job.state is ComputeJobState.QUEUED
    assert "stopped Krater Compute on Vast.ai" in job.state_reason
    assert fake.instances == {}
    assert compute_halt.saves_first(db_session, provider="vast")

    provider_settings.pause(db_session, admin, "vast", reason="Now", now=NOW, mode=compute_halt.STOP_EMERGENCY)
    assert not compute_halt.saves_first(db_session, provider="vast")
    provider_settings.resume(db_session, admin, "vast", reason="Fixed", now=NOW + timedelta(minutes=1))
    _pass(db_session, client, NOW + timedelta(minutes=2))
    assert job.state is ComputeJobState.STARTING
    # The rows of one transaction share their created_at, and Postgres gives them in no set order without one.
    stopping = sa.select(AuditEvent.action).where(AuditEvent.action.like("compute_provider%"))
    pause, resume = provider_settings.AUDIT_PAUSE, provider_settings.AUDIT_RESUME
    assert sorted(db_session.scalars(stopping)) == sorted([pause, pause, resume])


# -- Live prices ---------------------------------------------------------------------------------------------


def test_live_prices_show_the_multiplied_price(db_session) -> None:
    _multiplier(db_session, 2000)
    row = _checked(db_session, _market(), _shape(db_session))
    # $0.40 an hour and 32 GB at $0.10 a GB-month, times 0.2.
    assert 80_000 < row.cheapest_microusd < 82_000


def test_the_cheapest_now_table_shows_the_multiplied_price(db_session) -> None:
    from krater.models import LivePrice

    _multiplier(db_session, 2000)
    db_session.add(LivePrice(gpu_name="A100 SXM4", rental_type="ondemand", requested_at=NOW))
    db_session.flush()

    live_prices.check_table(db_session, _market().client(), disk_gb=32, clock=lambda: NOW, pause_seconds=0)

    row = db_session.get(LivePrice, ("A100 SXM4", "ondemand"))
    assert 80_000 < row.cheapest_microusd < 82_000
