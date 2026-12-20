"""`FakeLambda`: an in-memory Lambda cloud API, served through an `httpx.MockTransport`, for dev and tests.

It models what costs money to get wrong, with levers for each:

- machines that boot later and end later: `tick()` moves `booting` to `active` and `terminating` to `terminated`
  (the world moves only when a test says so; `settle()` finishes everything);
- no capacity for a type in a region (`no_capacity`), over the account's quota (`over_quota`), both 400s as Lambda
  answers them;
- a machine Lambda takes back (`preempt`) or calls unhealthy (`set_status`);
- 429s with `Retry-After` (`throttle`), and Lambda's limit of one launch every 12 seconds (`launch_limit=True`, on the
  fake's clock);
- a revoked key (`revoke_key`).

Every request is kept in `requests` (method, path, JSON body). The instance-type names and descriptions are made up in
Lambda's style; the prices are Lambda's published per-GPU prices (lambda.com/pricing, 2026-12-19) times the GPUs. The
`gpu_description` strings are the forms a live account saw on 2026-12-20 ("N/A" for a CPU type).
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from krater.lambda_cloud.client import LambdaClient

API_HOST = "cloud.lambda.com"
FAKE_API_KEY = "secret_fake-lambda-key_0f1e2d3c4b5a"
FAKE_SSH_KEY = "krater-fake"

#: `(name, gpu_description, gpus, cents per hour, vcpus, memory GiB, storage GiB, architecture, regions)`.
FAKE_TYPES: tuple[tuple[str, str, int, int, int, int, int, str, tuple[str, ...]], ...] = (
    ("gpu_1x_a10", "A10 (24 GB PCIe)", 1, 129, 30, 226, 1331, "x86_64", ("us-east-1", "us-west-1")),
    ("gpu_1x_a6000", "RTX A6000 (48 GB)", 1, 109, 14, 100, 512, "x86_64", ("us-south-1",)),
    ("gpu_1x_rtx6000", "RTX 6000 (24 GB)", 1, 69, 14, 46, 512, "x86_64", ("us-west-1",)),
    ("gpu_1x_a100_sxm4", "A100 (40 GB SXM4)", 1, 199, 30, 220, 512, "x86_64", ("us-east-1",)),
    ("gpu_1x_h100_pcie", "H100 (80 GB PCIe)", 1, 379, 26, 225, 1024, "x86_64", ("us-west-3",)),
    ("gpu_1x_gh200", "GH200 (96 GB)", 1, 259, 64, 432, 4096, "arm64", ("us-east-3",)),
    ("gpu_2x_h100_sxm5", "H100 (80 GB SXM5)", 2, 958, 52, 450, 5632, "x86_64", ()),  # no capacity anywhere
    ("gpu_8x_v100", "Tesla V100 (16 GB)", 8, 632, 88, 448, 5939, "x86_64", ("us-south-1",)),
    ("cpu_4x_general", "N/A", 0, 20, 4, 16, 100, "x86_64", ("us-east-1",)),
)


@dataclass
class _Instance:
    id: str
    name: str
    instance_type: str
    region: str
    tags: list[dict[str, str]]
    user_data: str = field(repr=False)
    image: dict[str, str] | None
    firewall_rulesets: list[dict[str, str]]
    ssh_key_names: list[str]
    status: str = "booting"
    #: Ticks left until the status moves on (booting -> active, terminating -> terminated).
    ticks: int = 0

    def json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "ip": "198.51.100.7" if self.status == "active" else None,
            "private_ip": "10.0.2.7",
            "status": self.status,
            "ssh_key_names": list(self.ssh_key_names),
            "file_system_names": [],
            "region": {"name": self.region, "description": self.region},
            "instance_type": {"name": self.instance_type},
            "hostname": f"{self.id[:8]}.lambda.example",
            "is_reserved": False,
            "first_healthy": None,
            "actions": {},
            "tags": [dict(t) for t in self.tags],
        }


class FakeLambda:
    """See the module docstring. `boot_ticks` and `terminate_ticks` set how long a machine takes to come up and to
    end."""

    def __init__(
        self,
        *,
        api_key: str = FAKE_API_KEY,
        ssh_keys: tuple[str, ...] = (FAKE_SSH_KEY,),
        boot_ticks: int = 2,
        terminate_ticks: int = 1,
        launch_limit: bool = False,
    ) -> None:
        self.api_key = api_key
        self.ssh_keys = set(ssh_keys)
        self.boot_ticks = boot_ticks
        self.terminate_ticks = terminate_ticks
        self.launch_limit = launch_limit
        self.types = {t[0]: t for t in FAKE_TYPES}
        #: Regions with capacity now, per type; `no_capacity` takes them away.
        self.capacity: dict[str, set[str]] = {t[0]: set(t[8]) for t in FAKE_TYPES}
        self.instances: dict[str, _Instance] = {}
        self.requests: list[tuple[str, str, Any]] = []
        #: Seconds on the fake's clock (`client()` reads it); move it with `advance_clock`.
        self.now = 1_000_000.0
        self._ids = itertools.count(1)
        self._throttle: list[float | None] = []
        self._over_quota = False
        self._last_launch: float | None = None

    # -- Building a client ------------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self, *, regions: tuple[str, ...] = (), transport: httpx.BaseTransport | None = None) -> LambdaClient:
        """A real `LambdaClient` served by this fake; `transport` wraps `handle` (a test's timeouts, say)."""
        return LambdaClient(
            self.api_key,
            ssh_key_name=FAKE_SSH_KEY,
            regions=regions,
            base_url=f"https://{API_HOST}",
            http_client=httpx.Client(transport=transport if transport is not None else self.transport()),
            clock=lambda: self.now,
            sleep=self.advance_clock,
        )

    # -- Levers --------------------------------------------------------------------------------------

    def tick(self, times: int = 1) -> None:
        for _ in range(times):
            for instance in list(self.instances.values()):
                if instance.status not in ("booting", "terminating"):
                    continue
                instance.ticks -= 1
                if instance.ticks > 0:
                    continue
                if instance.status == "booting":
                    instance.status = "active"
                else:
                    instance.status = "terminated"

    def settle(self) -> None:
        for _ in range(100):
            if not any(i.status in ("booting", "terminating") for i in self.instances.values()):
                return
            self.tick()
        raise AssertionError("FakeLambda: machines never settled")

    def no_capacity(self, instance_type: str, region: str | None = None) -> None:
        """No capacity for `instance_type` in `region` (every region if `None`): searches leave it out, and a launch
        there is refused."""
        if region is None:
            self.capacity[instance_type].clear()
        else:
            self.capacity[instance_type].discard(region)

    def over_quota(self) -> None:
        """The next launch is refused: the account is over its quota."""
        self._over_quota = True

    def preempt(self, instance_id: str) -> None:
        self.instances[instance_id].status = "preempted"

    def set_status(self, instance_id: str, status: str) -> None:
        self.instances[instance_id].status = status

    def throttle(self, times: int = 1, *, retry_after: float | None = 3) -> None:
        """The next `times` calls answer 429."""
        self._throttle.extend([retry_after] * times)

    def revoke_key(self) -> None:
        self.api_key = "revoked"

    def advance_clock(self, seconds: float) -> None:
        self.now += seconds

    # -- Serving ---------------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != API_HOST:
            return _error(404, "global/not-found", "unknown host")
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.headers.get("Authorization") != f"Bearer {self.api_key}":
            return _error(401, "global/invalid-api-key", "API key was invalid, expired, or deleted.")
        if self._throttle:
            retry_after = self._throttle.pop(0)
            headers = {} if retry_after is None else {"Retry-After": str(int(retry_after))}
            return httpx.Response(
                429, headers=headers, json={"error": {"code": "global/rate-limited", "message": "Too many requests"}}
            )
        method, path = request.method, request.url.path
        if (method, path) == ("GET", "/api/v1/instance-types"):
            return _data(self._instance_types())
        if (method, path) == ("POST", "/api/v1/instance-operations/launch"):
            return self._launch(body or {})
        if (method, path) == ("POST", "/api/v1/instance-operations/terminate"):
            return self._terminate(body or {})
        if (method, path) == ("GET", "/api/v1/instances"):
            return httpx.Response(200, json={"data": [i.json() for i in self.instances.values()], "page_token": None})
        if method == "GET" and path.startswith("/api/v1/instances/"):
            instance = self.instances.get(path.rsplit("/", 1)[1])
            if instance is None:
                return _error(404, "global/object-does-not-exist", "Specified instance does not exist.")
            return _data(instance.json())
        return _error(404, "global/not-found", f"{method} {path} isn't something FakeLambda serves")

    def _instance_types(self) -> dict[str, Any]:
        found = {}
        for name, description, count, cents, vcpus, memory, storage, arch, _ in FAKE_TYPES:
            found[name] = {
                "instance_type": {
                    "name": name,
                    "description": f"{count}x {description}",
                    "gpu_description": description,
                    "price_cents_per_hour": cents,
                    "specs": {"vcpus": vcpus, "memory_gib": memory, "storage_gib": storage, "gpus": count},
                    "architecture": arch,
                },
                "regions_with_capacity_available": [
                    {"name": region, "description": region} for region in sorted(self.capacity[name])
                ],
            }
        return found

    def _launch(self, body: dict[str, Any]) -> httpx.Response:
        if self.launch_limit and self._last_launch is not None and self.now - self._last_launch < 12:
            return httpx.Response(
                429, headers={"Retry-After": "12"}, json={"error": {"code": "global/rate-limited", "message": "slow"}}
            )
        for key in ("region_name", "instance_type_name", "ssh_key_names"):
            if key not in body:
                return _error(400, "global/invalid-parameters", f"{key} is required")
        keys = body["ssh_key_names"]
        if not isinstance(keys, list) or len(keys) != 1:
            return _error(400, "global/invalid-parameters", "Currently, exactly one SSH key must be specified.")
        if keys[0] not in self.ssh_keys or body["instance_type_name"] not in self.types:
            return _error(404, "global/object-does-not-exist", "A resource named in the launch doesn't exist.")
        name = body.get("name")
        if name is not None and (not isinstance(name, str) or len(name) > 64):
            return _error(400, "global/invalid-parameters", "name is at most 64 characters")
        if self._over_quota:
            self._over_quota = False
            return _error(400, "global/quota-exceeded", "Quota exceeded.")
        if body["region_name"] not in self.capacity[body["instance_type_name"]]:
            return _error(
                400,
                "instance-operations/launch/insufficient-capacity",
                "Not enough capacity to fulfill launch request.",
            )
        instance_id = f"{next(self._ids):032x}"
        self.instances[instance_id] = _Instance(
            id=instance_id,
            name=name or "",
            instance_type=body["instance_type_name"],
            region=body["region_name"],
            tags=list(body.get("tags") or []),
            user_data=body.get("user_data") or "",
            image=body.get("image"),
            firewall_rulesets=list(body.get("firewall_rulesets") or []),
            ssh_key_names=list(keys),
            ticks=self.boot_ticks,
        )
        self._last_launch = self.now
        return _data({"instance_ids": [instance_id]})

    def _terminate(self, body: dict[str, Any]) -> httpx.Response:
        ids = body.get("instance_ids")
        if not isinstance(ids, list) or not ids:
            return _error(400, "global/invalid-parameters", "instance_ids is required")
        missing = [i for i in ids if i not in self.instances]
        if missing:
            return _error(404, "global/object-does-not-exist", "Specified instance does not exist.")
        ended = []
        for instance_id in ids:
            instance = self.instances[instance_id]
            if instance.status not in ("terminating", "terminated"):
                instance.status, instance.ticks = "terminating", self.terminate_ticks
            ended.append(instance.json())
        return _data({"terminated_instances": ended})


def _data(data: Any) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message, "suggestion": None}})
