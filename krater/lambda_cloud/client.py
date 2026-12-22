"""`LambdaClient`: the only code that talks to Lambda's cloud API (docs/compute/lambda.md).

Rules it follows, from Lambda's API reference:

- `https://cloud.lambda.com/api/v1/...`, the key as `Authorization: Bearer`. Answers are `{"data": ...}`; errors
  `{"error": {"code", "message", "suggestion"}}`, and Krater branches on `code`.
- About one request a second, and one launch every 12 seconds (the client waits out the gap); a 429
  (`global/rate-limited`) says when to retry in `Retry-After`, and a rate-limited launch is a refusal (nothing was
  made). Instance types (every type, its price and the regions with capacity) are one call, kept for
  `catalog_seconds` so a scheduler pass searching for many jobs asks once.
- There is no stop or start: a machine runs, and bills, until it's terminated. `stop_instance` and `start_instance`
  refuse, and Lambda's registration says it can't stop machines.
- A terminating or terminated machine is gone: `show_instance` is `None` and listings leave it out, as Vast's
  destroyed instances vanish. Billing ends at terminate.
- No spot, no usage or charges API, no credit balance: `charges` is `[]` and `account_credit` `None`, without a call.
- The key and the launch's user data (the runner's environment) never reach a log line, a repr or an exception.

Only Krater's worker builds one of these.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx

from krater.lambda_cloud.errors import LambdaRateLimitedError, LambdaRequestFailedError, LambdaUnavailableError
from krater.lambda_cloud.types import (
    ENDED,
    IMAGE_CUDA,
    InstanceType,
    LambdaInstance,
    LaunchRequest,
    canonical_gpu,
    instance_from_json,
    launch_body,
    parse_offer_id,
)
from krater.net_retry import LookupRetry
from krater.providers import gpus
from krater.providers.launch import hide_logins
from krater.providers.money import usd_to_microusd
from krater.providers.types import SEARCH_RESULT_CAP, Charge, Offer, OfferQuery, SearchQuota

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://cloud.lambda.com"
#: How long one instance-types answer serves searches.
CATALOG_SECONDS = 60.0
#: Lambda's launch limit: one every 12 seconds.
LAUNCH_GAP = 12.0


class LambdaClient:
    """A typed client for the Lambda calls Krater Compute needs. `http_client` and `clock` (seconds, monotonic) are
    injectable for tests, backed by `krater.lambda_cloud.fake.FakeLambda`. `regions` limits offers to those regions
    (empty: any). `ssh_key_name` is the account's SSH key every launch names: Lambda requires exactly one."""

    def __init__(
        self,
        api_key: str,
        *,
        ssh_key_name: str,
        regions: tuple[str, ...] = (),
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        catalog_seconds: float = CATALOG_SECONDS,
    ) -> None:
        if not api_key:
            raise ValueError("LambdaClient needs an API key")
        self._api_key = api_key
        self._ssh_key_name = ssh_key_name
        self._regions = tuple(regions)
        self._base_url = base_url.rstrip("/")
        self._http = http_client if http_client is not None else httpx.Client(timeout=timeout_seconds)
        self._clock = clock
        self._sleep = sleep
        self._retry = LookupRetry("Lambda", sleep=lambda seconds: self._sleep(seconds))
        self._last_launch: float | None = None
        self._catalog_seconds = catalog_seconds
        self._catalog: tuple[float, list[InstanceType]] | None = None
        self._unnamed: set[str] = set()
        #: Lambda has no search quota; kept for the `ComputeProvider` protocol.
        self.search_quota: SearchQuota | None = None

    def __repr__(self) -> str:
        return f"LambdaClient(base_url={self._base_url!r}, regions={self._regions!r})"

    # -- Offers ----------------------------------------------------------------------------------------

    def instance_types(self) -> list[InstanceType]:
        """Every instance type, from Lambda at most once per `catalog_seconds`."""
        now = self._clock()
        if self._catalog is not None and now - self._catalog[0] < self._catalog_seconds:
            return self._catalog[1]
        data = self._request("GET", "/api/v1/instance-types")
        if not isinstance(data, dict):
            raise LambdaUnavailableError("Lambda's instance types weren't a JSON object")
        found = [InstanceType.from_json(name, item) for name, item in data.items() if isinstance(item, dict)]
        self._catalog = (now, found)
        return found

    def forget_catalog(self) -> None:
        """Ask Lambda again on the next search."""
        self._catalog = None

    def search_offers(self, query: OfferQuery) -> list[Offer]:
        """Instance types with capacity now in the allowed regions that match `query`, cheapest first. Lambda rents
        on demand only: an interruptible search finds nothing."""
        if query.rental_type == "bid" or query.machine_id is not None or query.min_direct_ports > 0:
            return []
        if query.num_gpus == 0 and query.gpu_names:
            return []
        if query.min_cuda is not None and query.min_cuda > IMAGE_CUDA:
            return []
        wanted = _wanted_gpus(query.gpu_names)
        offers = []
        for kind in self.instance_types():
            if kind.architecture != "x86_64" or kind.gpus != query.num_gpus or kind.storage_gib < query.disk_gb:
                continue  # an arm64 type (GH200) can't run the runner or most images
            named = (gpus.CPU, None) if kind.gpus == 0 else canonical_gpu(kind.gpu_description)
            if named is None:
                if kind.name not in self._unnamed:
                    self._unnamed.add(kind.name)
                    logger.warning(
                        "krater.lambda: no canonical GPU for %s (%r); left out", kind.name, kind.gpu_description
                    )
                continue
            gpu_name, gpu_ram_mb = named
            if wanted is not None and gpu_name not in wanted:
                continue
            if query.min_gpu_ram_gb is not None and (gpu_ram_mb or 0) < query.min_gpu_ram_gb * 1000:
                continue
            if query.min_cpu_cores is not None and kind.vcpus < query.min_cpu_cores:
                continue
            if query.min_memory_gb is not None and kind.memory_gib < query.min_memory_gb:
                continue
            if query.max_price_microusd is not None and usd_to_microusd(kind.hourly) > query.max_price_microusd:
                continue
            for region in kind.regions:
                if not self._regions or region in self._regions:
                    offers.append(kind.offer(region, gpu_name, gpu_ram_mb))
        offers.sort(key=lambda o: (o.on_demand_price, o.id))
        return offers[: min(query.limit, SEARCH_RESULT_CAP)]

    # -- Machines --------------------------------------------------------------------------------------

    def create_instance(self, offer_id: str, request: Any) -> str:
        """Launch the machine for `request` (a `LaunchRequest`) on the offer `<type>@<region>`; its id."""
        if not isinstance(request, LaunchRequest):
            raise TypeError("LambdaClient.create_instance takes a LaunchRequest")
        instance_type, region = parse_offer_id(offer_id)
        body = launch_body(request, instance_type=instance_type, region=region, ssh_key_name=self._ssh_key_name)
        if self._last_launch is not None:
            wait = LAUNCH_GAP - (self._clock() - self._last_launch)
            if wait > 0:
                self._sleep(wait)  # Lambda takes one launch every 12 seconds
        try:
            data = self._request("POST", "/api/v1/instance-operations/launch", json=body)
        except LambdaRateLimitedError as exc:
            # Lambda launched nothing: refuse, so the scheduler requeues the job rather than looking for a machine.
            raise LambdaRequestFailedError(str(exc), status_code=429, error="global/rate-limited") from exc
        finally:
            self._last_launch = self._clock()  # not before the request: it may wait for a DNS lookup first
        ids = data.get("instance_ids") if isinstance(data, dict) else None
        if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str):
            # Lambda took the launch: the next pass finds the machine by its label.
            raise LambdaUnavailableError("Lambda's launch answer had no single instance id")
        return ids[0]

    def show_instance(self, instance_id: str) -> LambdaInstance | None:
        """The machine, or `None` once it's terminating or gone."""
        try:
            data = self._request("GET", f"/api/v1/instances/{_safe(instance_id)}")
        except LambdaRequestFailedError as exc:
            if exc.not_found:
                return None
            raise
        if not isinstance(data, dict) or str(data.get("status", "")).lower() in ENDED:
            return None
        return instance_from_json(data)

    def list_instances(self, *, label_prefix: str | None = None) -> list[LambdaInstance]:
        """Every machine on the account that hasn't ended, whose label starts with `label_prefix` if given. Without
        paging parameters Lambda answers with every instance at once."""
        data = self._request("GET", "/api/v1/instances")
        if not isinstance(data, list):
            raise LambdaUnavailableError("Lambda's instance list wasn't a JSON list")
        found = []
        for item in data:
            if not isinstance(item, dict) or str(item.get("status", "")).lower() in ENDED:
                continue
            instance = instance_from_json(item)
            if label_prefix is None or (instance.label or "").startswith(label_prefix):
                found.append(instance)
        return found

    def change_bid(self, instance_id: str, price: Decimal) -> None:
        del instance_id, price
        raise LambdaRequestFailedError("Lambda has no bids: it rents on demand only", error="no_bids")

    def stop_instance(self, instance_id: str) -> None:
        del instance_id
        raise LambdaRequestFailedError("Lambda can't stop a machine, only terminate it", error="no_stop")

    def start_instance(self, instance_id: str) -> None:
        del instance_id
        raise LambdaRequestFailedError("Lambda can't start a stopped machine: it has none", error="no_stop")

    def destroy_instance(self, instance_id: str) -> bool:
        """Terminate the machine. `False` when it's already gone or terminating. Callers confirm with
        `show_instance`, which is `None` from the moment Lambda accepts the terminate."""
        if self.show_instance(instance_id) is None:
            return False
        try:
            self._request("POST", "/api/v1/instance-operations/terminate", json={"instance_ids": [instance_id]})
        except LambdaRequestFailedError as exc:
            if exc.not_found:
                return False
            raise
        return True

    # -- Account -------------------------------------------------------------------------------------

    def charges(self, since: Any, until: Any) -> list[Charge]:
        """Nothing: Lambda has no usage API, so Krater's own estimate is the spend."""
        del since, until
        return []

    def list_ssh_keys(self) -> list[dict[str, Any]]:
        return []

    def account_credit(self) -> Decimal | None:
        """`None`: Lambda has no API for the account's balance."""
        return None

    # -- HTTP ----------------------------------------------------------------------------------------

    def _request(self, method: str, path: str, *, json: dict | None = None) -> Any:
        """One call; the answer's `data`."""
        what = f"{method} {path}"
        try:
            response = self._retry(
                lambda: self._http.request(
                    method,
                    f"{self._base_url}{path}",
                    json=json,
                    headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
                    follow_redirects=False,
                )
            )
        except httpx.TimeoutException as exc:
            raise LambdaUnavailableError(f"Lambda timed out on {what}") from exc
        except httpx.HTTPError as exc:
            raise LambdaUnavailableError(f"could not reach Lambda for {what}: {type(exc).__name__}") from exc
        status = response.status_code
        if status == 429:
            raise LambdaRateLimitedError(f"Lambda rate-limited {what}", retry_after=_retry_after(response))
        if status >= 500:
            raise LambdaUnavailableError(f"Lambda answered {status} to {what}")
        try:
            body = response.json()
        except ValueError:
            body = None
        if 300 <= status < 400:
            raise LambdaRequestFailedError(f"Lambda redirected {what} ({status})", status_code=status)
        if status >= 400:
            error = body.get("error") if isinstance(body, dict) else None
            code = error.get("code") if isinstance(error, dict) and isinstance(error.get("code"), str) else None
            message = error.get("message") if isinstance(error, dict) and isinstance(error.get("message"), str) else ""
            code = hide_logins(code) if code else None
            raise LambdaRequestFailedError(
                f"Lambda refused {what} ({status}, {code or 'no error code'}): {hide_logins(message)[:300]}",
                status_code=status,
                error=code,
            )
        if not isinstance(body, dict) or "data" not in body:
            raise LambdaUnavailableError(f"Lambda answered {what} without data")
        return body["data"]


def _safe(instance_id: str) -> str:
    """An instance id as a path segment. Lambda's ids are hex; anything else names no instance."""
    if not instance_id or not instance_id.isalnum():
        raise LambdaRequestFailedError(f"no Lambda instance {instance_id!r}", status_code=404, error="global/not-found")
    return instance_id


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return float(response.headers["Retry-After"])
    except (KeyError, ValueError):
        return None


def _wanted_gpus(names: tuple[str, ...]) -> frozenset[str] | None:
    """Canonical names a query accepts, a family's variants included; `None` for any GPU."""
    if not names:
        return None
    wanted = set()
    for name in names:
        model = gpus.model(name)
        wanted.add(model.name if model is not None else name)
        if model is not None:
            wanted.update(model.variants)
    return frozenset(wanted)
