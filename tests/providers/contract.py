"""The provider contract kit: one suite every compute provider's fake and client must pass (docs/compute/providers.md,
"Adding a provider").

A provider's test module imports these tests and gives them a `harness` fixture (a `Harness`) for its own fake:

    from tests.providers.contract import *  # noqa: F403

    @pytest.fixture
    def harness() -> Harness:
        ...

The tests read the provider's capabilities and skip what they turn off (charges, say). What they pin is what Krater
Compute relies on and can't check for itself: a machine is found by its label even when the create's answer was lost,
a destroy is confirmed by `show_instance` returning `None`, every machine has a `Phase` whatever the provider says,
every failure is a `krater.providers.errors` subclass, offers are priced and named in Krater's terms (a CPU-only
search, with `ProviderInfo.cpu_only`, finds only CPU-only machines), and the runner's token never reaches a repr or a
log line.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from krater.compute import launch as compute_launch
from krater.providers import ComputeProvider, Launch, Phase, ProviderInfo, gpus
from krater.providers.errors import ProviderError, ProviderUnavailableError
from krater.providers.types import Offer, OfferQuery

#: The runner token every launch in the suite carries; it must never show up in a repr or a log line.
TOKEN = "contract-token-0f9e8d7c6b5a"

_labels = itertools.count(1)


@dataclass
class Harness:
    """A provider under test: its registration, a client against its fake, and the fake's levers."""

    info: ProviderInfo
    client: ComputeProvider
    #: An instance id the account has never had, in the provider's own format.
    missing_id: str
    #: The next create does its work, then its answer is lost (the call raises as on a timeout).
    lose_next_create: Callable[[], None]
    #: Every call times out from now on.
    time_out: Callable[[], None]
    #: Put a status of the provider's own that Krater has never seen on an instance; `None` when the provider's
    #: fake stores only `Phase`s.
    set_unknown_status: Callable[[str, str], None] | None = None
    #: Have the provider bill an instance; required with `capabilities.charges`.
    add_charge: Callable[[str], None] | None = None
    #: Calls the provider answers without asking it, so a timeout can't reach them: Lambda has no charges or credit
    #: API, and refuses to stop or start a machine (it can only terminate one).
    answers_offline: frozenset[str] = frozenset()
    #: Ids of the instances made in this test, for cleanup and the charges check.
    made: list[str] = field(default_factory=list)

    @property
    def num_gpus(self) -> int:
        """What the suite's machines have: a GPU, or none for a provider that has only CPU-only machines."""
        return 0 if self.info.gpu_names == frozenset() else 1


def _rental(harness: Harness) -> str:
    return "ondemand" if harness.info.capabilities.on_demand else "bid"


def _offer(harness: Harness) -> Offer:
    offers = harness.client.search_offers(
        OfferQuery(rental_type=_rental(harness), num_gpus=harness.num_gpus, disk_gb=16)
    )
    assert offers, "the fake has no offer to rent"
    return offers[0]


def _launch(harness: Harness, offer: Offer, *, label: str | None = None) -> Launch:
    bid = None
    if _rental(harness) == "bid":
        bid = offer.interruptible_price if offer.interruptible_price is not None else offer.on_demand_price
    return Launch(
        image="ubuntu:24.04",
        disk_gb=16,
        label=label or f"krater-contract-{next(_labels):05d}-",  # the dash: no label is a prefix of another
        bootstrap=compute_launch.bootstrap_script("0" * 64),
        bid_price=bid,
        num_gpus=harness.num_gpus,
        env={"KRATER_JOB_TOKEN": TOKEN, "KRATER_RUNNER_URL": "https://krater.example"},
    )


def _create(harness: Harness, *, label: str | None = None) -> tuple[str, Launch]:
    offer = _offer(harness)
    sent = _launch(harness, offer, label=label)
    instance_id = harness.client.create_instance(offer.id, harness.info.create_request(sent))
    assert isinstance(instance_id, str) and instance_id
    harness.made.append(instance_id)
    return instance_id, sent


# -- Finding machines by label -----------------------------------------------------------------------------------


def test_contract_create_then_list_finds_the_label(harness: Harness) -> None:
    instance_id, sent = _create(harness)

    found = harness.client.list_instances(label_prefix=sent.label)

    assert [(i.id, i.label) for i in found] == [(instance_id, sent.label)]
    assert harness.client.show_instance(instance_id).label == sent.label
    assert all(i.label.startswith("krater-contract-") for i in harness.client.list_instances(label_prefix="krater-con"))


def test_contract_a_lost_create_answer_is_found_by_label(harness: Harness) -> None:
    offer = _offer(harness)
    sent = _launch(harness, offer)
    harness.lose_next_create()

    with pytest.raises(ProviderError) as lost:
        harness.client.create_instance(offer.id, harness.info.create_request(sent))

    # The scheduler takes a lost answer for "may have happened" and looks for the machine by label next pass.
    assert isinstance(lost.value, ProviderUnavailableError) or getattr(lost.value, "may_have_happened", False)
    found = harness.client.list_instances(label_prefix=sent.label)
    assert [i.label for i in found] == [sent.label]


# -- Destroying ------------------------------------------------------------------------------------------------


def test_contract_show_is_none_after_a_confirmed_destroy_and_destroy_twice_is_safe(harness: Harness) -> None:
    instance_id, _ = _create(harness)

    assert harness.client.destroy_instance(instance_id) is True
    assert harness.client.show_instance(instance_id) is None
    assert harness.client.destroy_instance(instance_id) is False
    assert harness.client.show_instance(harness.missing_id) is None


# -- Phases ----------------------------------------------------------------------------------------------------


def test_contract_every_instance_has_a_phase(harness: Harness) -> None:
    _create(harness)
    _create(harness)

    listed = harness.client.list_instances()

    assert listed and all(isinstance(i.phase, Phase) for i in listed)
    assert all(isinstance(i.stopping, bool) for i in listed)


def test_contract_an_unknown_provider_status_maps_to_a_phase_and_never_raises(harness: Harness) -> None:
    if harness.set_unknown_status is None:
        pytest.skip("the fake stores only Phases: the provider has no statuses of its own")
    instance_id, _ = _create(harness)
    harness.set_unknown_status(instance_id, "recalibrating_flux")

    shown = harness.client.show_instance(instance_id)
    listed = harness.client.list_instances()

    assert isinstance(shown.phase, Phase)
    assert all(isinstance(i.phase, Phase) for i in listed)


# -- Errors ----------------------------------------------------------------------------------------------------


def _calls(harness: Harness, instance_id: str, *, bids: bool | None = None) -> dict[str, Callable[[], object]]:
    """Every call on `instance_id`; `change_bid` only with `bids` (the provider's capability unless given)."""
    since = datetime.now(UTC) - timedelta(days=1)
    calls: dict[str, Callable[[], object]] = {
        "search_offers": lambda: harness.client.search_offers(
            OfferQuery(rental_type=_rental(harness), num_gpus=harness.num_gpus)
        ),
        "show_instance": lambda: harness.client.show_instance(instance_id),
        "list_instances": lambda: harness.client.list_instances(),
        "stop_instance": lambda: harness.client.stop_instance(instance_id),
        "start_instance": lambda: harness.client.start_instance(instance_id),
        "destroy_instance": lambda: harness.client.destroy_instance(instance_id),
        "account_credit": lambda: harness.client.account_credit(),
        "list_ssh_keys": lambda: harness.client.list_ssh_keys(),
        "charges": lambda: harness.client.charges(since, datetime.now(UTC)),
    }
    if harness.info.capabilities.bids if bids is None else bids:
        calls["change_bid"] = lambda: harness.client.change_bid(instance_id, _offer(harness).on_demand_price)
    return calls


def test_contract_a_timeout_is_provider_unavailable(harness: Harness) -> None:
    instance_id, _ = _create(harness)
    harness.time_out()

    for name, call in _calls(harness, instance_id).items():
        if name == "list_ssh_keys" and not harness.info.capabilities.ssh:
            continue  # a provider without SSH may answer from nothing
        if name in harness.answers_offline:
            try:
                call()  # answered without the provider: the timeout can't reach it
            except ProviderUnavailableError as exc:
                pytest.fail(f"{name} is in answers_offline but asked the provider: {exc}")
            except ProviderError:
                pass  # refusing (a provider that can't stop machines) is fine
            continue
        with pytest.raises(ProviderUnavailableError):
            call()
        # The scheduler catches nothing else: anything raised must be one of the neutral errors.


def test_contract_calls_on_a_machine_the_account_lacks_raise_only_provider_errors(harness: Harness) -> None:
    # change_bid too, bids or not: a provider without them refuses it with a ProviderError.
    for name, call in _calls(harness, harness.missing_id, bids=True).items():
        try:
            call()
        except ProviderError:
            pass
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"{name} on a missing machine raised {type(exc).__name__}, not a ProviderError: {exc}")


# -- Offers ----------------------------------------------------------------------------------------------------


def test_contract_offers_carry_a_canonical_gpu_name_and_no_negative_price(harness: Harness) -> None:
    offers = harness.client.search_offers(OfferQuery(rental_type=_rental(harness)))

    if harness.info.gpu_names == frozenset():
        assert offers == []  # the CPU-only search below finds its machines
        return
    assert offers
    for offer in offers:
        assert gpus.canonical(offer.gpu_name) == offer.gpu_name, offer.gpu_name
        assert isinstance(offer.id, str) and offer.num_gpus >= 1  # a GPU search finds no CPU-only machine
        prices = [offer.on_demand_price, offer.disk_price_gb_month, offer.fixed_hourly]
        if offer.interruptible_price is not None:
            prices.append(offer.interruptible_price)
        assert all(p >= 0 for p in prices), offer
        assert offer.transfer_in_microusd_per_gb >= 0 and offer.transfer_out_microusd_per_gb >= 0
        if harness.info.gpu_names is not None:
            assert offer.gpu_name in harness.info.gpu_names


def test_contract_a_cpu_only_search_finds_only_cpu_machines(harness: Harness) -> None:
    if not harness.info.cpu_only:
        pytest.skip("the provider has no CPU-only machines")
    query = OfferQuery(rental_type=_rental(harness), num_gpus=0, min_cpu_cores=4, min_memory_gb=8)

    offers = harness.client.search_offers(query)

    assert offers, "a provider with cpu_only needs a CPU-only offer in its fake"
    for offer in offers:
        assert offer.num_gpus == 0 and offer.gpu_name == gpus.CPU, offer
        assert offer.cpu_cores is not None and offer.cpu_cores >= 4
        assert offer.memory_gb is None or offer.memory_gb >= 8


# -- The runner's token ----------------------------------------------------------------------------------------


def test_contract_the_token_never_reaches_a_repr_or_a_log_line(harness: Harness, caplog) -> None:
    offer = _offer(harness)
    sent = _launch(harness, offer)
    caplog.set_level(logging.DEBUG)

    request = harness.info.create_request(sent)
    instance_id = harness.client.create_instance(offer.id, request)
    harness.made.append(instance_id)
    harness.client.show_instance(instance_id)
    harness.client.list_instances()
    harness.client.destroy_instance(instance_id)

    assert TOKEN not in repr(request) and TOKEN not in str(request)
    assert TOKEN not in repr(sent)
    assert TOKEN not in caplog.text


# -- Charges ---------------------------------------------------------------------------------------------------


def test_contract_charges_name_instances_krater_knows(harness: Harness) -> None:
    if not harness.info.capabilities.charges:
        pytest.skip("the provider reports no charges")
    assert harness.add_charge is not None, "a provider with charges needs harness.add_charge"
    first, _ = _create(harness)
    second, _ = _create(harness)
    harness.add_charge(first)
    harness.add_charge(second)

    now = datetime.now(UTC)
    charges = harness.client.charges(now - timedelta(days=1), now)

    billed = {c.instance_id for c in charges if c.instance_id is not None}
    assert billed == {first, second}
    assert all(c.amount >= 0 for c in charges)


__all__ = [name for name in dir() if name.startswith("test_contract_")] + ["Harness", "TOKEN"]
