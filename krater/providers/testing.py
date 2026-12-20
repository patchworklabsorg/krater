"""`FakeCloud`: a small in-memory provider, for tests of more than one provider at once. Never registered outside
tests (`register_fake_cloud`).

It sells machines at fixed prices from a list of offers, keeps the instances Krater creates by their label, and lets
a test move each one through `Phase`s, fail a call, report a moving price or set the account's credit. Nothing here
is Vast-shaped: a provider with no bids, no boxes and no search quota unless the test asks for them.
"""

from __future__ import annotations

import dataclasses
import itertools
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from krater.providers import Capabilities, ComputeProvider, Launch, Phase, ProviderInfo, gpus, register, registered
from krater.providers.errors import ProviderRequestFailedError, ProviderUnavailableError
from krater.providers.types import Charge, ChargeItem, Instance, Offer, OfferQuery, SearchQuota

#: What `FakeCloud` can do unless a test says otherwise: batch jobs on demand or interruptible at the cloud's own
#: price, nothing Vast-shaped.
CLOUD_CAPABILITIES = Capabilities(
    on_demand=True,
    interruptible=True,
    bids=False,
    outbid_pauses=False,
    stop_start=False,
    ssh=False,
    self_stop=False,
    charges=False,
    search_quota=False,
)


def cloud_offer(offer_id: str, gpu_name: str = "RTX 3060", *, hourly: str = "0.05", spot: str | None = "0.03") -> Offer:
    """One of the cloud's machine types: `hourly` on demand, `spot` interruptible (dollars an hour), 32 GB disk at
    $0.10 a GB-month, data at $0.002 per GB each way. The machine id is the offer's own, as a cloud's size in a region
    (not one host)."""
    return Offer(
        id=offer_id,
        machine_id=f"size-{offer_id}",
        gpu_name=gpu_name,
        num_gpus=1,
        gpu_ram_mb=24_576,
        on_demand_price=Decimal(hourly),
        interruptible_price=Decimal(spot) if spot is not None else None,
        disk_price_gb_month=Decimal("0.10"),
        transfer_in_microusd_per_gb=2_000,
        transfer_out_microusd_per_gb=2_000,
        reliability=0.99,
        perf=None,
    )


def cpu_offer(
    offer_id: str, *, cores: int = 8, memory_gb: int = 32, hourly: str = "0.04", spot: str | None = "0.02"
) -> Offer:
    """One of the cloud's CPU-only machine types (`num_gpus = 0`), priced as `cloud_offer`'s."""
    return dataclasses.replace(
        cloud_offer(offer_id, gpus.CPU, hourly=hourly, spot=spot),
        num_gpus=0,
        gpu_ram_mb=None,
        cpu_cores=cores,
        memory_gb=memory_gb,
    )


@dataclass
class FakeCloud(ComputeProvider):
    """The account: its offers, the instances Krater made, and what a test wants to go wrong."""

    offers: list[Offer] = field(default_factory=lambda: [cloud_offer("c-1")])
    instances: dict[str, dict[str, Any]] = field(default_factory=dict)
    credit: Decimal | None = None
    search_quota: SearchQuota | None = None
    #: Method names that raise `ProviderUnavailableError` (the cloud's API down) until removed; `CALLS` is them all.
    failing: set[str] = field(default_factory=set)
    #: Method names whose next call does its work and then raises `ProviderUnavailableError`, as an answer lost on
    #: the way back (a create the cloud made though Krater never heard).
    lose_next: set[str] = field(default_factory=set)
    #: Offer ids whose create is refused as "can't rent this now" (`ProviderRequestFailedError.unavailable`).
    unavailable: set[str] = field(default_factory=set)
    queries: list[OfferQuery] = field(default_factory=list)
    charged: list[Charge] = field(default_factory=list)
    _ids: Any = field(default_factory=lambda: itertools.count(9001))

    #: Every call `failing` can take down.
    CALLS = frozenset(
        {
            "search_offers",
            "create_instance",
            "show_instance",
            "list_instances",
            "stop_instance",
            "start_instance",
            "destroy_instance",
            "charges",
            "account_credit",
        }
    )

    def _call(self, name: str) -> None:
        if name in self.failing:
            raise ProviderUnavailableError(f"fake cloud: {name} is down")

    def _answer(self, name: str) -> None:
        if name in self.lose_next:
            self.lose_next.discard(name)
            raise ProviderUnavailableError(f"fake cloud: {name}'s answer was lost")

    def _known(self, instance_id: str) -> dict[str, Any]:
        row = self.instances.get(instance_id)
        if row is None:
            raise _Refused(f"fake cloud: no instance {instance_id}", status_code=404)
        return row

    def search_offers(self, query: OfferQuery) -> list[Offer]:
        self._call("search_offers")
        self.queries.append(query)
        # A CPU-only search (`num_gpus = 0`) finds only CPU-only machines, and a GPU search none of them.
        found = [o for o in self.offers if (o.num_gpus == 0) == (query.num_gpus == 0)]
        found = [o for o in found if not query.gpu_names or o.gpu_name in query.gpu_names]
        if query.min_cpu_cores is not None:
            found = [o for o in found if o.cpu_cores is not None and o.cpu_cores >= query.min_cpu_cores]
        if query.min_memory_gb is not None:
            found = [o for o in found if o.memory_gb is not None and o.memory_gb >= query.min_memory_gb]
        if query.rental_type == "bid":
            found = [o for o in found if o.interruptible_price is not None]
        return found[: query.limit]

    def create_instance(self, offer_id: str, request: Any) -> str:
        self._call("create_instance")
        if offer_id in self.unavailable:
            raise _Unavailable(f"fake cloud: offer {offer_id} has no capacity", status_code=409)
        offer = next(o for o in self.offers if o.id == offer_id)
        launch: Launch = request
        instance_id = f"vm-{next(self._ids)}"
        self.instances[instance_id] = {
            "label": launch.label,
            "offer": offer,
            "phase": Phase.PROVISIONING,
            "launch": launch,
            "current_hourly": None,
            "status_msg": None,
        }
        self._answer("create_instance")
        return instance_id

    def _shape(self, instance_id: str) -> Instance:
        row = self.instances[instance_id]
        return Instance(
            id=instance_id,
            label=row["label"],
            phase=row["phase"],
            stopping=False,
            status=row["phase"].value,
            status_msg=row["status_msg"],
            machine_id=row["offer"].machine_id,
            ssh_host=None,
            ssh_port=None,
            public_ipaddr=None,
            current_hourly=row["current_hourly"],
        )

    def show_instance(self, instance_id: str) -> Instance | None:
        self._call("show_instance")
        return self._shape(instance_id) if instance_id in self.instances else None

    def list_instances(self, *, label_prefix: str | None = None) -> list[Instance]:
        self._call("list_instances")
        return [
            self._shape(i)
            for i, row in self.instances.items()
            if label_prefix is None or (row["label"] or "").startswith(label_prefix)
        ]

    def change_bid(self, instance_id: str, price: Decimal) -> None:
        raise _Refused("fake cloud: no bids", status_code=400)

    def stop_instance(self, instance_id: str) -> None:
        self._call("stop_instance")
        self._known(instance_id)["phase"] = Phase.STOPPED

    def start_instance(self, instance_id: str) -> None:
        self._call("start_instance")
        self._known(instance_id)["phase"] = Phase.PROVISIONING

    def destroy_instance(self, instance_id: str) -> bool:
        self._call("destroy_instance")
        return self.instances.pop(instance_id, None) is not None

    def charges(self, since: datetime, until: datetime) -> list[Charge]:
        self._call("charges")
        return list(self.charged)

    def list_ssh_keys(self) -> list[dict[str, Any]]:
        return []

    def account_credit(self) -> Decimal | None:
        self._call("account_credit")
        return self.credit

    # -- Test helpers --------------------------------------------------------------------------------------

    def set_phase(self, instance_id: str, phase: Phase, *, status_msg: str | None = None) -> None:
        self.instances[instance_id]["phase"] = phase
        self.instances[instance_id]["status_msg"] = status_msg

    def set_price(self, instance_id: str, hourly: str | None) -> None:
        """The cloud's price for this machine moved (a spot price)."""
        self.instances[instance_id]["current_hourly"] = Decimal(hourly) if hourly is not None else None

    def add_charge(self, instance_id: str, amount: str) -> None:
        row = self.instances[instance_id]
        self.charged.append(
            Charge(
                instance_id=instance_id,
                label=row["label"],
                amount=Decimal(amount),
                items=(ChargeItem("compute", Decimal(amount), None, kind="gpu"),),
                start=None,
                end=None,
            )
        )


class _Refused(ProviderRequestFailedError):
    """The fake cloud answered and refused."""

    def __init__(self, message: str, *, status_code: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error


class _Unavailable(_Refused):
    @property
    def unavailable(self) -> bool:
        return True


def register_fake_cloud(
    name: str = "cloud",
    *,
    funding: str = "cash",
    self_stop_method: str = "shutdown",
    ends_on_exit: bool = False,
    cpu_only: bool = False,
    **capabilities: bool,
) -> ProviderInfo:
    """Register a `FakeCloud` provider called `name` (its client comes from the test, through `run_all`'s `clients`),
    paid for as `funding` says, stopping itself by `self_stop_method` when `self_stop` is on. Tests remove it again
    (the `cloud` fixture's `monkeypatch`)."""
    info = ProviderInfo(
        name=name,
        title="Fake Cloud",
        capabilities=dataclasses.replace(CLOUD_CAPABILITIES, **capabilities),
        self_stop_method=self_stop_method if capabilities.get("self_stop") else None,
        client=lambda settings: None,
        create_request=lambda launch: launch,
        machine_is_host=False,
        funding=funding,
        ends_on_exit=ends_on_exit,
        cpu_only=cpu_only,
    )
    assert name not in registered() or registered()[name].title == "Fake Cloud"
    register(info)
    return info


__all__ = ["CLOUD_CAPABILITIES", "FakeCloud", "cloud_offer", "cpu_offer", "register_fake_cloud"]
