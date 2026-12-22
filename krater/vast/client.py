"""`VastClient`: the only code that talks to Vast.ai's REST API.

Rules learned on the live API (2026-10-11 spike; see docs/compute/vast-api.md), all enforced here:

- Every path ends with a slash. Without it Vast answers **308 and does nothing**, even for DELETE, so redirects are
  never followed and any 3xx is an error (`VastRedirectError`).
- Instances are listed with `GET /api/v1/instances/` (25 per page, `next_token` -> `after_token`); the v0 list is
  gone (410). `GET /api/v0/instances/{id}/` still works and answers `{"instances": null}` for an unknown id.
- A create response carries `instance_api_key`, the new container's own key (it can start, stop and destroy that
  instance). `create_instance` returns the id alone and no response body ever reaches a log or an exception.
- Log downloads (`result_url`) live on another host: they're fetched **without** the Authorization header.
- The org key is sent only as `Authorization: Bearer`, never in a URL.
- Searches count against a **daily quota of rows** (20,000 for the staging account, reset at 00:00 UTC). Every search
  answer carries `x-ratelimit-limit/remaining/reset`; the client keeps the latest as `search_quota`, and a 429 with
  `search_quota_exceeded` raises `VastSearchQuotaError` with the reset time. The worker shares one client, so the
  scheduler and price history see the same numbers.
- **A call that is safe to repeat is repeated** when Vast doesn't answer, answers 5xx or rate-limits it: reads, and the
  calls that set a state rather than add something (stop, start, bid, destroy). A create isn't: it's sent again only
  when it certainly never reached Vast (no connection, or a 429). Any other failed create is settled by its label.
- **An answer Krater can't read is an error, never "nothing there".** An instance list without its list, or an
  instance that can't be parsed, must not look like machines that are gone.

Only Krater's worker builds one of these: the portal never holds the Vast key.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

from krater.net_retry import LookupRetry, lookup_failed
from krater.providers.launch import hide_logins
from krater.vast.errors import (
    VastRateLimitedError,
    VastRedirectError,
    VastRequestFailedError,
    VastSearchQuotaError,
    VastUnavailableError,
)
from krater.vast.types import (
    Charge,
    CreateInstance,
    Instance,
    Offer,
    OfferQuery,
    SearchQuota,
    query_body,
    vast_id,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://console.vast.ai"
#: Vast's page size for the v1 instance list is at most 25.
INSTANCE_PAGE_SIZE = 25
#: Vast's page size for charges is at most 500.
CHARGES_PAGE_SIZE = 500
#: Pages read of one list before Krater takes it for a page token that never ends (5,000 instances, 100,000 charges).
MAX_PAGES = 200
#: How long to wait before each further try of a call that is safe to repeat.
RETRY_WAITS = (1.0, 3.0)
#: A call isn't tried again once it has taken this many seconds: a scheduler pass holds the job's row while it waits,
#: and a member's cancel waits for that row.
RETRY_WINDOW = 20.0
#: The longest `Retry-After` waited out within a call. A longer one is left to the next scheduler pass.
MAX_RETRY_AFTER = 10.0
#: After a call failed every try, the next ones get a single try for this long: with Vast down, a scheduler pass over
#: many machines must not wait out every retry for each of them.
DOWN_SECONDS = 60.0


class VastClient:
    """A typed client for the Vast calls Krater Compute needs. `http_client` (and `logs_http_client`, for log
    downloads) are injectable for tests, e.g. backed by `krater.vast.fake.FakeVast`."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.Client | None = None,
        logs_http_client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key:
            raise ValueError("VastClient needs an API key")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._http = http_client if http_client is not None else httpx.Client(timeout=timeout_seconds)
        # A separate client so nothing configured on the API client (headers, auth) can reach the log host.
        self._logs_http = logs_http_client if logs_http_client is not None else httpx.Client(timeout=timeout_seconds)
        self._sleep = sleep
        self._retry = LookupRetry("Vast", sleep=lambda seconds: self._sleep(seconds), clock=monotonic)
        self._monotonic = monotonic
        # Until when Vast counts as down (`DOWN_SECONDS`), on the monotonic clock.
        self._down_until: float | None = None
        #: The latest search quota Vast reported; `None` until the first search answers.
        self.search_quota: SearchQuota | None = None

    def __repr__(self) -> str:
        return f"VastClient(base_url={self._base_url!r})"

    # -- Offers ----------------------------------------------------------------------------------------

    def search_offers(self, query: OfferQuery) -> list[Offer]:
        """Offers matching `query`, cheapest `dph_total` first. Vast returns at most 512 per search."""
        path = "/api/v0/bundles/"
        data = self._request("POST", path, json=query_body(query), on_response=self._note_search_quota, repeat=True)
        rows = _rows(data, "offers", f"POST {path}")
        offers = _readable(rows, Offer.from_json, "offer")
        if rows and not offers:
            # Not "no offers": Vast must have changed its answer, and every job would wait for good without a word.
            raise VastUnavailableError(f"none of the {len(rows)} offers Vast returned could be read")
        return offers

    def _note_search_quota(self, response: httpx.Response) -> None:
        """Keep the quota a search answer reports; on `search_quota_exceeded`, raise `VastSearchQuotaError`."""
        headers = response.headers
        try:
            quota = SearchQuota(
                limit=int(headers["x-ratelimit-limit"]),
                remaining=int(headers["x-ratelimit-remaining"]),
                reset_at=datetime.fromtimestamp(int(headers["x-ratelimit-reset"]), tz=UTC),
            )
        except (KeyError, ValueError, OverflowError):
            quota = None
        if quota is not None:
            self.search_quota = quota
        if response.status_code != 429:
            return
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("error") == "search_quota_exceeded":
            if quota is None:
                retry_after = body.get("retry_after")
                seconds = int(retry_after) if isinstance(retry_after, int | float) else 3600
                quota = SearchQuota(
                    limit=int(body.get("limit") or 0),
                    remaining=0,
                    reset_at=datetime.fromtimestamp(time.time() + seconds, tz=UTC),
                )
            self.search_quota = SearchQuota(limit=quota.limit, remaining=0, reset_at=quota.reset_at)
            raise VastSearchQuotaError(
                f"Vast's daily search quota is used up until {quota.reset_at:%H:%M} UTC", reset_at=quota.reset_at
            )

    # -- Instances -------------------------------------------------------------------------------------

    def create_instance(self, offer_id: str, request: CreateInstance) -> str:
        """Rent `offer_id` and start `request` on it. Returns the new instance id; record it before anything
        else can fail. The response's `instance_api_key` is dropped here and never stored or logged."""
        data = self._request("PUT", f"/api/v0/asks/{vast_id(offer_id)}/", json=request.to_body())
        try:
            return str(vast_id(data.get("new_contract")))
        except ValueError:
            # Vast said yes, so there may well be a machine: with the 200, the caller looks for it by its label.
            raise VastRequestFailedError("Vast's create response had no new_contract id", status_code=200) from None

    def show_instance(self, instance_id: str) -> Instance | None:
        """The instance, or `None` when Vast says the account has no such instance (destroyed, or never ours)."""
        path = f"/api/v0/instances/{vast_id(instance_id)}/"
        try:
            data = self._request("GET", path, params={"owner": "me"}, repeat=True)
        except VastRequestFailedError as exc:
            if exc.error == "no_such_instance":
                return None
            raise
        if "instances" in data and data["instances"] is None:
            return None
        try:
            return Instance.from_json(data["instances"])
        except _UNREADABLE as exc:
            raise VastUnavailableError(f"Vast's answer to GET {path} couldn't be read ({type(exc).__name__})") from exc

    def list_instances(self, *, label_prefix: str | None = None) -> list[Instance]:
        """Every instance on the account (all pages). `label_prefix` filters client-side. One of those that can't be
        read makes the whole list unusable: without it a lost create would look like one that made nothing, and be
        rented again. The scheduler then asks for each machine by its id, and rents nothing."""
        rows = self._pages("/api/v1/instances/", "instances", {"limit": INSTANCE_PAGE_SIZE})
        found = []
        for raw in rows:
            label = raw.get("label") if isinstance(raw, dict) else None
            if label_prefix is not None and isinstance(raw, dict) and not str(label or "").startswith(label_prefix):
                continue
            try:
                found.append(Instance.from_json(raw))
            except _UNREADABLE as exc:
                raise VastUnavailableError(f"Vast's list has an instance ({label}) that couldn't be read") from exc
        return found

    def change_bid(self, instance_id: str, price: Decimal) -> None:
        """Set an interruptible instance's bid, in dollars per hour."""
        self._request(
            "PUT",
            f"/api/v0/instances/bid_price/{vast_id(instance_id)}/",
            json={"client_id": "me", "price": float(price)},
            repeat=True,
        )

    def stop_instance(self, instance_id: str) -> None:
        """Stop the container. The GPU stops billing; the disk keeps billing. A member can start a stopped
        instance again with the container's own key, so budget and runtime stops must `destroy_instance`."""
        self._request("PUT", f"/api/v0/instances/{vast_id(instance_id)}/", json={"state": "stopped"}, repeat=True)

    def start_instance(self, instance_id: str) -> None:
        """Start a stopped instance. Vast restarts it only if the machine's GPU is still free."""
        self._request("PUT", f"/api/v0/instances/{vast_id(instance_id)}/", json={"state": "running"}, repeat=True)

    def destroy_instance(self, instance_id: str) -> bool:
        """Destroy the instance and its disk. Returns `False` if Vast says it doesn't exist (already gone).
        Callers confirm with `show_instance` that it really is gone."""
        try:
            self._request("DELETE", f"/api/v0/instances/{vast_id(instance_id)}/", repeat=True)
        except VastRequestFailedError as exc:
            if exc.status_code == 404 or exc.error == "no_such_instance":
                return False
            raise
        return True

    def request_logs(self, instance_id: str, *, tail: int = 200, attempts: int = 6, wait_seconds: float = 3.0) -> str:
        """The container's last `tail` log lines. Vast writes them to a URL on another host a moment after the
        request; that URL is fetched without Krater's Authorization header. The text is the member's own
        output: show it to them, don't log it."""
        data = self._request("PUT", f"/api/v0/instances/request_logs/{vast_id(instance_id)}/", json={"tail": str(tail)})
        url = data.get("result_url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise VastRequestFailedError("Vast's request_logs response had no https result_url")
        for attempt in range(attempts):
            try:
                response = self._logs_http.get(url, follow_redirects=False)
            except httpx.HTTPError as exc:
                raise VastUnavailableError(f"could not fetch instance logs: {type(exc).__name__}") from exc
            if response.status_code == 200 and response.text.strip():
                return response.text
            if attempt + 1 < attempts:
                self._sleep(wait_seconds)
        return ""

    # -- Account -------------------------------------------------------------------------------------

    def list_ssh_keys(self) -> list[dict[str, Any]]:
        """SSH keys on the account. Krater keeps none: Vast may install them in every instance."""
        data = self._request_any("GET", "/api/v0/ssh/")
        if isinstance(data, list):
            return data
        keys = data.get("keys") if isinstance(data, dict) else None
        return keys if isinstance(keys, list) else []

    def account_credit(self) -> Decimal | None:
        """Credit left on the account, in dollars: `credit` from `GET /api/v0/users/current/`. `None` if the answer
        has none."""
        data = self._request("GET", "/api/v0/users/current/", repeat=True)
        raw = data.get("credit") if isinstance(data, dict) else None
        if raw is None:
            return None
        try:
            return Decimal(str(raw))
        except ArithmeticError:
            return None

    # -- Billing ---------------------------------------------------------------------------------------

    def charges(self, since: datetime, until: datetime) -> list[Charge]:
        """Instance charges for the days from `since` to `until` (all pages). Fresh within about a minute."""
        filters = {
            "day": {"gte": int(since.timestamp()), "lte": int(until.timestamp())},
            "type": {"in": ["instance"]},
        }
        params = {"select_filters": json.dumps(filters), "limit": CHARGES_PAGE_SIZE}
        rows = self._pages("/api/v0/charges/", "results", params)
        try:
            # All or nothing: a bill with a row left out would look like a complete one.
            return [Charge.from_json(raw) for raw in rows]
        except _UNREADABLE as exc:
            raise VastUnavailableError(f"Vast's charges couldn't be read ({type(exc).__name__})") from exc

    # -- Plumbing --------------------------------------------------------------------------------------

    def _pages(self, path: str, key: str, params: dict[str, Any]) -> list[Any]:
        """Every row of a list that Vast answers in pages. A page token that comes back twice would go round for
        ever, and hold the scheduler's lock with it: that's an error."""
        rows: list[Any] = []
        seen: set[str] = set()
        after: str | None = None
        while True:
            data = self._request("GET", path, params=params | ({"after_token": after} if after else {}), repeat=True)
            rows.extend(_rows(data, key, f"GET {path}"))
            after = data.get("next_token")
            if not after:
                return rows
            if str(after) in seen or len(seen) >= MAX_PAGES:
                raise VastUnavailableError(f"Vast's pages for GET {path} never end")
            seen.add(str(after))

    def _request_any(self, method: str, path: str) -> Any:
        """Like `_request`, for the few reads that answer with a bare JSON list."""
        return self._request(method, path, allow_list=True, repeat=True)

    def _request(self, method: str, path: str, *, repeat: bool = False, **options: Any) -> Any:
        """One call, tried again after `RETRY_WAITS` when Vast doesn't answer, fails or rate-limits it. Without
        `repeat` (a create), only when the request certainly did nothing (`VastUnavailableError.not_done`)."""
        now = self._monotonic()
        waits = () if self._down_until is not None and now < self._down_until else RETRY_WAITS
        for wait in (*waits, None):
            try:
                data = self._send(method, path, **options)
            except VastSearchQuotaError:
                raise  # used up until midnight: trying again can't help
            except VastUnavailableError as exc:
                asked = exc.retry_after if isinstance(exc, VastRateLimitedError) else None
                looked_up = exc.__cause__ is not None and lookup_failed(exc.__cause__)  # `LookupRetry` tried it enough
                give_up = wait is None or looked_up or self._monotonic() - now >= RETRY_WINDOW
                if give_up or not (repeat or exc.not_done) or (asked or 0) > MAX_RETRY_AFTER:
                    if not isinstance(exc, VastRateLimitedError):
                        self._down_until = self._monotonic() + DOWN_SECONDS
                    raise
                logger.info("krater.vast: %s; trying again", exc)
                self._sleep(max(wait, asked or 0))
            except VastRequestFailedError:
                self._down_until = None  # it answered
                raise
            else:
                self._down_until = None
                return data
        raise AssertionError("unreachable")

    def _send(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
        allow_list: bool = False,
        on_response: Callable[[httpx.Response], None] | None = None,
    ) -> Any:
        if not path.endswith("/"):
            # Vast would answer 308 and do nothing; refuse before sending.
            raise ValueError(f"Vast paths must end with a slash: {path}")
        try:
            response = self._retry(
                lambda: self._http.request(
                    method,
                    f"{self._base_url}{path}",
                    json=json,
                    params=params,
                    headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
                    follow_redirects=False,
                )
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise VastUnavailableError(
                f"could not reach Vast for {method} {path}: {type(exc).__name__}", not_done=True
            ) from exc
        except httpx.TimeoutException as exc:
            raise VastUnavailableError(f"Vast timed out on {method} {path}") from exc
        except httpx.HTTPError as exc:
            raise VastUnavailableError(f"could not reach Vast for {method} {path}: {type(exc).__name__}") from exc

        if on_response is not None:
            on_response(response)
        status = response.status_code
        if 300 <= status < 400:
            raise VastRedirectError(
                f"Vast redirected {method} {path} ({status}); the request did nothing", status_code=status
            )
        if status == 429:
            raise VastRateLimitedError(
                f"Vast rate-limited {method} {path}", retry_after=_retry_after(response), not_done=True
            )
        if status >= 500 or status == 408:
            raise VastUnavailableError(f"Vast answered {status} to {method} {path}")

        try:
            data = response.json()
        except ValueError:
            data = None
        if allow_list and isinstance(data, list) and status < 400:
            return data
        if not isinstance(data, dict) and status < 400:
            # A maintenance page, or an answer cut short: Vast didn't answer the question.
            raise VastUnavailableError(f"Vast answered {status} to {method} {path} without a JSON object")
        if not isinstance(data, dict):
            raise VastRequestFailedError(
                f"Vast answered {status} to {method} {path} without a JSON object", status_code=status
            )
        if status >= 400 or data.get("success") is False:
            error = data.get("error") if isinstance(data.get("error"), str) else None
            # Field names only, never values: a create answer can carry the instance's API key.
            message = data.get("msg") or data.get("detail") or error or f"no message; fields {sorted(data)}"
            raise VastRequestFailedError(
                f"Vast refused {method} {path} ({status}): {hide_logins(str(message))[:300]}",
                status_code=status,
                error=hide_logins(error) if error else None,
            )
        return data


#: What reading a row of an unexpected shape raises (`ArithmeticError`: a price that isn't a number).
_UNREADABLE = (KeyError, TypeError, ValueError, AttributeError, ArithmeticError)


def _rows(data: dict[str, Any], key: str, call: str) -> list[Any]:
    """The list an answer carries under `key`. Without one, the answer isn't an empty list: it's unreadable."""
    rows = data.get(key)
    if not isinstance(rows, list):
        raise VastUnavailableError(f"Vast's answer to {call} had no list of {key}")
    return rows


def _readable[T](rows: list[Any], parse: Callable[[Any], T], what: str) -> list[T]:
    """The rows that can be read; one that can't is logged, by its id alone, and left out."""
    found = []
    for raw in rows:
        try:
            found.append(parse(raw))
        except _UNREADABLE as exc:
            row_id = raw.get("id") if isinstance(raw, dict) else None
            logger.error("krater.vast: %s %r couldn't be read: %s", what, row_id, type(exc).__name__)
    return found


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds from a `Retry-After` header; `None` without one, or for one given as a date."""
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return seconds if 0 <= seconds < float("inf") else None
