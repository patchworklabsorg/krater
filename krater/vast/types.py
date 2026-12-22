"""Data carried in and out of the Vast client.

Vast quotes money as JSON floats in dollars (per hour for prices, per GB-month for storage, per GB for
bandwidth). The client parses each one with `Decimal(str(x))`, so nothing downstream does float arithmetic on
money. Hourly *rates* need sub-cent precision (a bid is often $0.0587/h, and a 10% margin on it is half a cent), so
Krater stores rates as integer micro-dollars per hour (`*_microusd` columns; `usd_to_microusd`). Budgets and spend
totals stay in integer cents.

The facts these shapes follow were checked against the live API in the 2026-10-11 spike (see
docs/compute/vast-api.md).
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from krater.providers import gpus
from krater.providers import types as neutral
from krater.providers.launch import hide_logins
from krater.providers.money import MICROUSD_PER_USD, microusd_to_usd, usd_to_microusd
from krater.providers.phase import Phase
from krater.providers.types import (
    HOURS_PER_MONTH,
    SEARCH_RESULT_CAP,
    ChargeItem,
    OfferQuery,
    RentalType,
    SearchQuota,
)

__all__ = [
    "HOURS_PER_MONTH",
    "MICROUSD_PER_USD",
    "ONSTART_MAX_CHARS",
    "SEARCH_RESULT_CAP",
    "Charge",
    "ChargeItem",
    "CreateInstance",
    "Instance",
    "Offer",
    "OfferQuery",
    "RentalType",
    "SearchQuota",
    "dec",
    "microusd_to_usd",
    "query_body",
    "usd_to_microusd",
    "vast_id",
]

#: Vast's `onstart` limit (its docs say 4048 characters).
ONSTART_MAX_CHARS = 4048


def vast_id(value: str | int) -> int:
    """A provider id Krater holds as a string, as the integer Vast's paths and filters take. Anything but plain
    digits is refused, so an id from elsewhere can never change the path a request goes to."""
    text = str(value)
    if not (text.isascii() and text.isdigit()) or len(text) > 19:
        raise ValueError(f"not a Vast id: {text!r}")
    return int(text)


def dec(value: Any) -> Decimal | None:
    """A JSON number from Vast as a `Decimal`, through `str` so a float's binary noise isn't carried over.
    `None` (or a missing field) stays `None`."""
    if value is None or isinstance(value, bool):
        return None
    return Decimal(str(value))


def _price(raw: dict[str, Any], key: str) -> Decimal:
    """A price an offer must have. Raises `ValueError` when it's missing, negative or not a number."""
    price = dec(raw.get(key))
    if price is None or not price.is_finite() or price < 0:
        raise ValueError(f"no usable {key}")
    return price


def _maybe_price(value: Any) -> Decimal | None:
    """A price on one of Krater's own machines, where an odd value mustn't keep the machine from being watched."""
    try:
        return dec(value)
    except ArithmeticError:
        return None


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _id(value: Any) -> str | None:
    """One of Vast's integer ids as the string Krater keeps for every provider's ids."""
    number = _int(value)
    return None if number is None else str(number)


def _gpu_name(value: Any) -> str:
    """Vast's GPU name as Krater spells it (`krater.providers.gpus`). Vast's names are the canonical ones, so this
    changes only spacing and case; a model Krater doesn't know keeps Vast's name."""
    name = str(value or "")
    return gpus.canonical(name) or name


def _timestamp(value: Any) -> datetime | None:
    seconds = _float(value)
    return None if seconds is None else datetime.fromtimestamp(seconds, tz=UTC)


@dataclass(frozen=True, kw_only=True)
class Offer(neutral.Offer):
    """One rentable offer from a search (`POST /api/v0/bundles/`), with Vast's own fields kept beside the neutral ones.

    `dph_total` is the GPU price (`dph_base`) **plus disk at the search's `allocated_storage`**; `min_bid` is
    the GPU price alone. Never compare one with the other: use `gpu_price` and `full_hourly` instead.
    """

    gpu_frac: float | None
    dph_base: Decimal
    dph_total: Decimal
    min_bid: Decimal | None
    storage_cost: Decimal  # dollars per GB-month
    inet_up_cost: Decimal  # dollars per GB
    inet_down_cost: Decimal  # dollars per GB
    dlperf_per_dphtotal: float | None
    cuda_max_good: float | None
    direct_port_count: int
    disk_space: float | None  # GB free on the host
    geolocation: str | None
    verified: bool

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Offer:
        # A missing price raises: read as $0, the offer would be the cheapest there is, and Krater would rent it.
        dph_base = _price(raw, "dph_base")
        dph_total = dec(raw.get("dph_total")) or Decimal(0)
        min_bid = dec(raw.get("min_bid"))
        storage_cost = _price(raw, "storage_cost")
        inet_up_cost = _price(raw, "inet_up_cost")
        inet_down_cost = _price(raw, "inet_down_cost")
        dlperf_per_dphtotal = _float(raw.get("dlperf_per_dphtotal"))
        geolocation = raw.get("geolocation")
        return cls(
            id=str(int(raw["id"])),
            machine_id=_id(raw.get("machine_id")),
            gpu_name=_gpu_name(raw.get("gpu_name")),
            num_gpus=_int(raw.get("num_gpus")) or 0,
            gpu_ram_mb=_int(raw.get("gpu_ram")),
            on_demand_price=dph_base,
            interruptible_price=min_bid,
            disk_price_gb_month=storage_cost,
            # Vast's `inet_down_cost` is data into the machine, `inet_up_cost` data out of it.
            transfer_in_microusd_per_gb=usd_to_microusd(inet_down_cost),
            transfer_out_microusd_per_gb=usd_to_microusd(inet_up_cost),
            reliability=_float(raw.get("reliability")),
            # Vast reports deep-learning performance per dollar of its own `dph_total`; turned back into performance.
            perf=dlperf_per_dphtotal * float(dph_total) if dlperf_per_dphtotal else None,
            inet_down_mbps=_float(raw.get("inet_down")),
            inet_up_mbps=_float(raw.get("inet_up")),
            location=geolocation,
            cpu_cores=_int(raw.get("cpu_cores_effective")),
            # `cpu_ram` is MB, like `gpu_ram`.
            memory_gb=cpu_ram / 1000 if (cpu_ram := _float(raw.get("cpu_ram"))) is not None else None,
            gpu_frac=_float(raw.get("gpu_frac")),
            dph_base=dph_base,
            dph_total=dph_total,
            min_bid=min_bid,
            storage_cost=storage_cost,
            inet_up_cost=inet_up_cost,
            inet_down_cost=inet_down_cost,
            dlperf_per_dphtotal=dlperf_per_dphtotal,
            cuda_max_good=_float(raw.get("cuda_max_good")),
            direct_port_count=_int(raw.get("direct_port_count")) or 0,
            disk_space=_float(raw.get("disk_space")),
            geolocation=geolocation,
            verified=raw.get("verification") == "verified" if "verification" in raw else bool(raw.get("verified")),
        )


def query_body(query: OfferQuery) -> dict[str, Any]:
    """A neutral `OfferQuery` as Vast's search filter body, sorted by `dph_total` ascending server-side (which, at
    the job's own `disk_gb`, is the same order as `Offer.full_hourly` on demand). Vast's search took `order` by
    `min_bid` on 2026-11-13, for `order_by_price`. Vast has no CPU-only machines: a query with `num_gpus = 0` is a
    bug (submit refuses such a job for Vast first), so it raises rather than searching."""
    if query.num_gpus < 1:
        raise ValueError("Vast.ai has no CPU-only machines: a query needs num_gpus >= 1")
    body: dict[str, Any] = {
        "limit": min(query.limit, SEARCH_RESULT_CAP),
        "type": query.rental_type,
        "rentable": {"eq": True},
        "rented": {"eq": False},
        "num_gpus": {"eq": query.num_gpus},
        "reliability": {"gte": query.min_reliability},
        "disk_space": {"gte": query.disk_gb},
        # Prices `dph_total` at the job's real disk, not Vast's ~8 GB default.
        "allocated_storage": query.disk_gb,
        "order": [["min_bid" if query.order_by_price and query.rental_type == "bid" else "dph_total", "asc"]],
    }
    if query.verified:
        body["verified"] = {"eq": True}
    if len(query.gpu_names) == 1:
        body["gpu_name"] = {"eq": query.gpu_names[0]}
    elif query.gpu_names:
        body["gpu_name"] = {"in": list(query.gpu_names)}
    if query.min_gpu_ram_gb is not None:
        # In MB, like offers report it: Vast's own CLI multiplies a `gpu_ram>=24` query by 1000 before sending.
        # Not yet checked against the live API.
        body["gpu_ram"] = {"gte": query.min_gpu_ram_gb * 1000}
    if query.min_cuda is not None:
        body["cuda_max_good"] = {"gte": query.min_cuda}
    if query.min_direct_ports > 0:
        body["direct_port_count"] = {"gte": query.min_direct_ports}
    if query.machine_id is not None:
        body["machine_id"] = {"eq": vast_id(query.machine_id)}
    if query.max_price_microusd is not None:
        price = float(microusd_to_usd(query.max_price_microusd))
        body["min_bid" if query.rental_type == "bid" else "dph_total"] = {"lte": price}
    if query.max_transfer_microusd_per_gb is not None:
        per_gb = float(microusd_to_usd(query.max_transfer_microusd_per_gb))
        body["inet_down_cost"] = {"lte": per_gb}
        body["inet_up_cost"] = {"lte": per_gb}
    # A GPU job's minimums (`ComputeJob.cpu_cores`, `memory_gb`). Not yet checked against the live API.
    if query.min_cpu_cores is not None:
        body["cpu_cores_effective"] = {"gte": query.min_cpu_cores}
    if query.min_memory_gb is not None:
        body["cpu_ram"] = {"gte": query.min_memory_gb * 1000}  # MB, like `gpu_ram`
    return body


@dataclass(frozen=True)
class CreateInstance:
    """What to start on an offer (`PUT /api/v0/asks/{offer}/`). `bid_price` set means an interruptible
    rental at that bid; `None` means on demand.

    `env` and `ports` become Vast's `env` string of Docker flags. The runner gets its start through `onstart`
    (a shell script, at most `ONSTART_MAX_CHARS`) or `args` (the image entrypoint's arguments).
    """

    image: str
    disk_gb: int
    label: str
    bid_price: Decimal | None = None
    env: dict[str, str] = field(default_factory=dict)
    ports: tuple[int, ...] = ()
    onstart: str | None = None
    args: tuple[str, ...] | None = None
    runtype: str | None = None
    #: Ask Vast to refuse, rather than create a stopped instance, when the machine can't start it at once. Vast's
    #: default is false for an interruptible rental (`cancel_unavail` in its create reference).
    cancel_unavail: bool = False
    #: `docker login` arguments for a private image (`image_login` in Vast's create reference). Holds a password.
    image_login: str | None = None

    def __post_init__(self) -> None:
        if self.onstart is not None and len(self.onstart) > ONSTART_MAX_CHARS:
            raise ValueError(f"onstart is {len(self.onstart)} characters; Vast allows {ONSTART_MAX_CHARS}")
        for key in self.env:
            if not key.replace("_", "").isalnum() or key[0].isdigit():
                raise ValueError(f"not a valid environment variable name: {key!r}")

    def env_string(self) -> str:
        flags = [f"-e {shlex.quote(f'{key}={value}')}" for key, value in self.env.items()]
        flags += [f"-p {port}:{port}" for port in self.ports]
        return " ".join(flags)

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"image": self.image, "disk": self.disk_gb, "label": self.label}
        if self.bid_price is not None:
            body["price"] = float(self.bid_price)
        env = self.env_string()
        if env:
            body["env"] = env
        if self.onstart is not None:
            body["onstart"] = self.onstart
        if self.args is not None:
            body["args"] = list(self.args)
        if self.runtype is not None:
            body["runtype"] = self.runtype
        if self.cancel_unavail:
            body["cancel_unavail"] = True
        if self.image_login is not None:
            body["image_login"] = self.image_login
        return body

    def __repr__(self) -> str:
        # `env` carries member secrets (an HF token) and `image_login` a password; never put their values in a repr or
        # a log line.
        return (
            f"CreateInstance(image={self.image!r}, disk_gb={self.disk_gb}, label={self.label!r}, "
            f"bid_price={self.bid_price}, env_keys={sorted(self.env)}, ports={self.ports})"
        )


def _phase(actual_status: str | None, intended_status: str | None) -> Phase:
    """The neutral phase. `intended_status` `stopped` covers Krater's stop, an outbid machine and a runner's self-stop
    alike (Vast doesn't tell them apart). Vast never reports an ended machine, only a missing one, so nothing here is
    `GONE`."""
    if actual_status == "running":
        return Phase.RUNNING
    if intended_status == "stopped":
        return Phase.STOPPED
    if actual_status in (None, "loading", "created"):
        return Phase.PROVISIONING
    return Phase.INTERRUPTED


@dataclass(frozen=True, kw_only=True)
class Instance(neutral.Instance):
    """One of the account's instances, from `GET /api/v1/instances/` or `GET /api/v0/instances/{id}/`.

    `actual_status` is `None` while the image pulls, `running` once the container runs (the GPU is billed only
    from then), and something else when stopped, paused (an outbid interruptible) or exited. `gpu_util` lags a
    real GPU burst by 50-105 s and flickers, so it's only a fallback signal for idleness.

    `stopping` is true while Vast keeps `actual_status` at `running` for a while after a stop, with neither its
    intended nor its current state `running` any more.
    """

    actual_status: str | None
    intended_status: str | None
    cur_state: str | None
    next_state: str | None
    gpu_util: float | None
    cpu_util: float | None
    dph_total: Decimal | None
    dph_base: Decimal | None
    min_bid: Decimal | None
    is_bid: bool
    gpu_name: str | None
    num_gpus: int | None
    disk_space: float | None
    #: When the contract started (not when the machine last started running, so not `started_at`).
    start_date: datetime | None

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Instance:
        actual_status = raw.get("actual_status")
        intended_status = raw.get("intended_status")
        cur_state = raw.get("cur_state")
        min_bid = _maybe_price(raw.get("min_bid"))
        return cls(
            id=str(int(raw["id"])),
            label=raw.get("label"),
            phase=_phase(actual_status, intended_status),
            stopping="running" not in (intended_status, cur_state),
            status=actual_status,
            status_msg=hide_logins(raw["status_msg"]) if isinstance(raw.get("status_msg"), str) else None,
            machine_id=_id(raw.get("machine_id")),
            ssh_host=raw.get("ssh_host"),
            ssh_port=_int(raw.get("ssh_port")),
            public_ipaddr=raw.get("public_ipaddr"),
            ports=ports if isinstance(ports := raw.get("ports"), dict) else {},
            going_price=min_bid,
            actual_status=actual_status,
            intended_status=intended_status,
            cur_state=cur_state,
            next_state=raw.get("next_state"),
            gpu_util=_float(raw.get("gpu_util")),
            cpu_util=_float(raw.get("cpu_util")),
            dph_total=_maybe_price(raw.get("dph_total")),
            dph_base=_maybe_price(raw.get("dph_base")),
            min_bid=min_bid,
            is_bid=bool(raw.get("is_bid")),
            gpu_name=raw.get("gpu_name"),
            num_gpus=_int(raw.get("num_gpus")),
            disk_space=_float(raw.get("disk_space")),
            start_date=_timestamp(raw.get("start_date")),
        )

    def status_detail(self) -> dict[str, Any]:
        # Vast reports an outbid machine, one its host stopped and one stopped by hand on Vast's site the same way
        # (`intended_status` and `cur_state` "stopped", `actual_status` "exited"); these are the evidence.
        return {
            "actual_status": self.actual_status,
            "intended_status": self.intended_status,
            "cur_state": self.cur_state,
            "next_state": self.next_state,
            "status_msg": self.status_msg,
        }


#: Vast's charge item types, in Krater's words: `bwd` is data into the machine ("download"), `bwu` data out.
_ITEM_KINDS: dict[str, neutral.ChargeKind] = {
    "gpu": "gpu",
    "disk": "disk",
    "bwd": "transfer_in",
    "bwu": "transfer_out",
}


def _instance_source(source: str) -> str | None:
    """The Vast instance id, for a `source` of `instance-<id>`."""
    prefix = "instance-"
    number = source[len(prefix) :]
    if source.startswith(prefix) and number.isascii() and number.isdigit():
        return str(int(number))
    return None


@dataclass(frozen=True, kw_only=True)
class Charge(neutral.Charge):
    """One contract's charges from `GET /api/v0/charges/`. A row can span several days, and Vast rounds every
    amount to $0.001, so reconcile on an instance's cumulative total, never on sums of rounded daily rows."""

    source: str
    type: str

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Charge:
        metadata = raw.get("metadata") or {}
        source = str(raw.get("source") or "")
        return cls(
            instance_id=_instance_source(source),
            source=source,
            type=str(raw.get("type") or ""),
            start=_timestamp(raw.get("start")),
            end=_timestamp(raw.get("end")),
            amount=dec(raw.get("amount")) or Decimal(0),
            items=tuple(
                ChargeItem(
                    type=str(item.get("type") or ""),
                    amount=dec(item.get("amount")) or Decimal(0),
                    description=item.get("description"),
                    kind=_ITEM_KINDS.get(str(item.get("type") or ""), "other"),
                )
                for item in raw.get("items") or ()
            ),
            label=metadata.get("label") if isinstance(metadata, dict) else None,
        )
