"""Vast's answers as the neutral shapes in `krater.providers.types`: every neutral field, from recorded Vast JSON."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from krater.providers import Phase, ProviderRequestFailedError
from krater.providers import types as neutral
from krater.vast import Charge, Instance, Offer, VastRequestFailedError, query_body
from krater.vast.fake import _offer

#: An offer as Vast's search returned one on staging (2026-10-11), trimmed to the fields Krater reads.
RECORDED_OFFER = {
    "id": 28411022,
    "machine_id": 41833,
    "gpu_name": "RTX 4090",
    "num_gpus": 1,
    "gpu_ram": 24564,
    "gpu_frac": 1.0,
    "dph_base": 0.3,
    "dph_total": 0.3125,
    "min_bid": 0.2133,
    "storage_cost": 0.15,
    "inet_up_cost": 0.004,
    "inet_down_cost": 0.003,
    "reliability": 0.9967,
    "dlperf_per_dphtotal": 220.5,
    "cuda_max_good": 12.4,
    "direct_port_count": 40,
    "disk_space": 512.0,
    "geolocation": "Ohio, US",
    "verification": "verified",
    "inet_down": 812.3,
    "inet_up": 455.1,
}


def test_an_offer_fills_every_neutral_field() -> None:
    offer = Offer.from_json(RECORDED_OFFER)

    assert isinstance(offer, neutral.Offer)
    assert offer.id == "28411022"
    assert offer.machine_id == "41833"
    assert offer.gpu_name == "RTX 4090"
    assert offer.num_gpus == 1
    assert offer.gpu_ram_mb == 24564
    assert offer.on_demand_price == Decimal("0.3")
    assert offer.interruptible_price == Decimal("0.2133")
    assert offer.disk_price_gb_month == Decimal("0.15")
    # `inet_down_cost` is data into the machine, `inet_up_cost` data out of it.
    assert offer.transfer_in_microusd_per_gb == 3_000
    assert offer.transfer_out_microusd_per_gb == 4_000
    assert offer.reliability == pytest.approx(0.9967)
    assert offer.perf == pytest.approx(220.5 * 0.3125)
    assert offer.inet_down_mbps == pytest.approx(812.3)
    assert offer.inet_up_mbps == pytest.approx(455.1)
    assert offer.location == "Ohio, US"
    assert offer.fixed_hourly == 0


def test_offer_prices_keep_their_meaning() -> None:
    offer = Offer.from_json(RECORDED_OFFER)

    assert offer.gpu_price("bid") == Decimal("0.2133")
    assert offer.gpu_price("ondemand") == Decimal("0.3")
    assert offer.disk_hourly(73) == Decimal("0.15") * 73 / 730
    assert offer.full_hourly("ondemand", 73) == Decimal("0.3") + Decimal("0.015")
    assert offer.full_hourly("bid", 73, bid=Decimal("0.25")) == Decimal("0.25") + Decimal("0.015")


def test_an_offer_without_a_minimum_bid_or_a_score() -> None:
    raw = {**RECORDED_OFFER, "min_bid": None, "dlperf_per_dphtotal": None}
    offer = Offer.from_json(raw)

    assert offer.interruptible_price is None
    assert offer.gpu_price("bid") == offer.on_demand_price
    assert offer.perf is None


def test_the_fakes_offers_convert_too() -> None:
    raw = _offer(7, 8, "A100 SXM4", dph_base=0.8, min_bid=0.5, storage_cost=0.1, gpu_ram_mb=40960)
    offer = Offer.from_json(raw)
    assert (offer.on_demand_price, offer.interruptible_price, offer.machine_id) == (Decimal("0.8"), Decimal("0.5"), "8")


def _instance(**fields) -> dict:
    return {
        "id": 31000111,
        "label": "krater-job-1",
        "actual_status": "running",
        "intended_status": "running",
        "cur_state": "running",
        "next_state": "running",
        "status_msg": "success, running ghcr.io/alice/train:v3",
        "gpu_util": 87.0,
        "cpu_util": 12.0,
        "dph_total": 0.3125,
        "dph_base": 0.3,
        "min_bid": 0.2133,
        "is_bid": True,
        "machine_id": 41833,
        "gpu_name": "RTX 4090",
        "num_gpus": 1,
        "disk_space": 32.0,
        "start_date": 1_791_763_200.0,
        "ssh_host": "ssh4.vast.ai",
        "ssh_port": 31112,
        "public_ipaddr": "203.0.113.9",
        "ports": {"22/tcp": [{"HostPort": "31113"}]},
        **fields,
    }


def test_an_instance_fills_every_neutral_field() -> None:
    instance = Instance.from_json(_instance())

    assert isinstance(instance, neutral.Instance)
    assert instance.id == "31000111"
    assert instance.label == "krater-job-1"
    assert instance.phase is Phase.RUNNING
    assert instance.is_running
    assert instance.stopping is False
    assert instance.status == "running"
    assert instance.status_msg == "success, running ghcr.io/alice/train:v3"
    assert instance.machine_id == "41833"
    assert (instance.ssh_host, instance.ssh_port, instance.public_ipaddr) == ("ssh4.vast.ai", 31112, "203.0.113.9")
    assert instance.ports == {"22/tcp": [{"HostPort": "31113"}]}
    # Vast's `start_date` is the contract's start, not when the machine last started running.
    assert instance.started_at is None
    assert instance.current_hourly is None
    assert instance.going_price == Decimal("0.2133")
    assert instance.start_date == datetime(2026, 10, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("actual", "intended", "cur", "phase", "stopping"),
    [
        ("running", "running", "running", Phase.RUNNING, False),
        ("running", "stopped", "stopped", Phase.RUNNING, True),
        ("exited", "stopped", "stopped", Phase.STOPPED, True),
        (None, "running", "running", Phase.PROVISIONING, False),
        ("loading", "running", "running", Phase.PROVISIONING, False),
        ("exited", "running", "running", Phase.INTERRUPTED, False),
    ],
)
def test_instance_phases(actual, intended, cur, phase, stopping) -> None:
    instance = Instance.from_json(_instance(actual_status=actual, intended_status=intended, cur_state=cur))
    assert (instance.phase, instance.stopping, instance.status) == (phase, stopping, actual)


def test_an_instances_status_detail_is_vasts_four_fields() -> None:
    instance = Instance.from_json(_instance(actual_status="exited", intended_status="stopped", cur_state="stopped"))
    assert instance.status_detail() == {
        "actual_status": "exited",
        "intended_status": "stopped",
        "cur_state": "stopped",
        "next_state": "running",
        "status_msg": "success, running ghcr.io/alice/train:v3",
    }


def test_a_charge_fills_every_neutral_field() -> None:
    charge = Charge.from_json(
        {
            "source": "instance-31000111",
            "type": "instance",
            "start": 1_791_763_200.0,
            "end": 1_791_766_800.0,
            "amount": 0.316,
            "items": [
                {"type": "gpu", "amount": 0.3, "description": "GPU"},
                {"type": "disk", "amount": 0.005, "description": "Storage"},
                {"type": "bwd", "amount": 0.008, "description": "Download"},
                {"type": "bwu", "amount": 0.003, "description": "Upload"},
                {"type": "fee", "amount": 0.0, "description": None},
            ],
            "metadata": {"label": "krater-job-1"},
        }
    )

    assert isinstance(charge, neutral.Charge)
    assert charge.instance_id == "31000111"
    assert charge.label == "krater-job-1"
    assert charge.amount == Decimal("0.316")
    assert charge.start == datetime(2026, 10, 12, tzinfo=UTC)
    assert charge.end == datetime(2026, 10, 12, 1, tzinfo=UTC)
    assert [(item.type, item.kind) for item in charge.items] == [
        ("gpu", "gpu"),
        ("disk", "disk"),
        ("bwd", "transfer_in"),
        ("bwu", "transfer_out"),
        ("fee", "other"),
    ]
    assert charge.items[2].amount == Decimal("0.008")


def test_a_charge_that_isnt_an_instances() -> None:
    charge = Charge.from_json({"source": "storage-12", "amount": 0.1, "items": []})
    assert charge.instance_id is None


# -- OfferQuery --------------------------------------------------------------------------------------


def test_the_cache_key_is_stable() -> None:
    query = neutral.OfferQuery(gpu_names=("RTX 4090", "RTX 3090"), min_cuda=12.0, order_by_price=True)
    same = neutral.OfferQuery(gpu_names=("RTX 4090", "RTX 3090"), min_cuda=12.0, order_by_price=True)
    assert query.cache_key() == same.cache_key()
    assert query.cache_key() == query.cache_key()


_CHANGES = {
    "rental_type": "ondemand",
    "gpu_names": ("RTX 4090",),
    "min_gpu_ram_gb": 24.0,
    "num_gpus": 2,
    "disk_gb": 64,
    "min_reliability": 0.99,
    "min_cuda": 12.0,
    "min_direct_ports": 1,
    "machine_id": "41833",
    "verified": False,
    "limit": 8,
    "max_price_microusd": 400_000,
    "max_transfer_microusd_per_gb": 20_000,
    "order_by_price": True,
    "min_cpu_cores": 8,
    "min_memory_gb": 32,
    "image_key": "a" * 64,
    "must_verify": True,
}


def test_every_field_is_in_the_cache_key() -> None:
    from dataclasses import fields

    assert set(_CHANGES) == {f.name for f in fields(neutral.OfferQuery)}


@pytest.mark.parametrize(("field", "value"), list(_CHANGES.items()))
def test_the_cache_key_differs_when_any_field_differs(field: str, value) -> None:
    base = neutral.OfferQuery()
    assert neutral.OfferQuery(**{field: value}).cache_key() != base.cache_key()


def test_vasts_search_body_still_carries_cuda_and_the_price_order() -> None:
    body = query_body(neutral.OfferQuery(min_cuda=12.0, order_by_price=True))
    assert body["cuda_max_good"] == {"gte": 12.0}
    assert body["order"] == [["min_bid", "asc"]]
    assert query_body(neutral.OfferQuery())["order"] == [["dph_total", "asc"]]


# -- Refusals ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        VastRequestFailedError("gone", status_code=410, error="no_such_ask"),
        VastRequestFailedError("gone", status_code=410),
        VastRequestFailedError("no such ask", status_code=404, error="no_such_ask"),
        VastRequestFailedError("invalid_args: no_such_ask 28411022", status_code=404, error="invalid_args"),
        VastRequestFailedError(
            "error 400/3763: GPU conflict: requesting already rented gpus {205411}", status_code=400
        ),
    ],
)
def test_vasts_cant_rent_now_answers_set_unavailable(error: VastRequestFailedError) -> None:
    assert error.unavailable is True


@pytest.mark.parametrize(
    "error",
    [
        VastRequestFailedError("invalid_args: bad image", status_code=400, error="invalid_args"),
        VastRequestFailedError("unauthorized", status_code=401),
        VastRequestFailedError("success false", status_code=200),
    ],
)
def test_other_refusals_dont(error: VastRequestFailedError) -> None:
    assert error.unavailable is False


def test_a_provider_error_is_never_unavailable_unless_it_says() -> None:
    class Refused(ProviderRequestFailedError):
        status_code = 410
        error = "no_such_ask"

    assert Refused("no").unavailable is False
