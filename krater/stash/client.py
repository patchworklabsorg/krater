"""`StashClient`: `POST {KRATER_STASH_URL}/api/v1/archives`, `GET .../archives/{id}` and `GET .../api/v1/access`,
for follows `POST .../api/v1/follows`, `GET .../follows/{id}` and `DELETE .../follows/{id}`, and for the records of
completed projects' results `PUT` and `DELETE .../api/v1/results/{project id}`.

The client only reports what Stash answered. What an answer means (archived, retry, failed) is decided in
`krater.stash.sender`, `krater.stash.follows` and `krater.stash.results`, and for an access check in
`krater.stash.access`. See Stash's `docs/api.md` for the contract.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from krater.http_client import api_client

ARCHIVES_PATH = "/api/v1/archives"
FOLLOWS_PATH = "/api/v1/follows"
RESULTS_PATH = "/api/v1/results"
ACCESS_PATH = "/api/v1/access"

#: The `result` values of `GET /api/v1/access`.
ACCESS_RESULTS = frozenset({"readable", "needs_access", "not_checked"})


@dataclass(frozen=True)
class StashResponse:
    """What came back for one request. `status` is `None` when Stash didn't answer (a network error).
    `archive` is the archive (or result record) from a 200 or 201 body, else `None`; `follow` is the
    follow object (or, for the list, the body with `follows`) from a 200 or 201 body of a follow request."""

    status: int | None
    error: str | None = None  # Stash's `error` key, or a description of the network error
    body: str = ""
    archive: dict | None = None
    retry_after: float | None = None  # the `Retry-After` header of a 429, in seconds
    follow: dict | None = None


@dataclass(frozen=True)
class AccessResponse:
    """What came back for one access check. `status` is `None` when Stash didn't answer (a network error).
    `result` is Stash's `result` (`readable`, `needs_access` or `not_checked`) from a 200 body, else `None`."""

    status: int | None
    result: str | None = None
    bot: str | None = None  # the GitHub account Stash reads with, such as `pwlbot`
    error: str | None = None  # Stash's `error` key, or a description of the network error


class StashClient:
    """Talks to Stash's archive API. `http_client` is injectable for tests (`httpx.MockTransport`)."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 10.0, http_client: httpx.Client | None = None):
        self._url = f"{base_url.rstrip('/')}{ARCHIVES_PATH}"
        self._access_url = f"{base_url.rstrip('/')}{ACCESS_PATH}"
        self._follows_url = f"{base_url.rstrip('/')}{FOLLOWS_PATH}"
        self._results_url = f"{base_url.rstrip('/')}{RESULTS_PATH}"
        self._http = http_client if http_client is not None else api_client(timeout_seconds=timeout_seconds)

    def create_archive(self, *, url: str, note: str, reference: dict[str, str], token: str) -> StashResponse:
        """Ask Stash to archive `url`. 201 is a new archive; 200 means the same submission and URL were archived
        before (Stash answers with that archive)."""
        payload = {"url": url, "note": note, "reference": reference}
        return self._send("POST", self._url, token, json=payload, follow=False)

    def get_archive(self, archive_id: str, *, token: str) -> StashResponse:
        """The current state of one archive."""
        return self._send("GET", f"{self._url}/{archive_id}", token, follow=False)

    def check_access(self, url: str, *, token: str) -> AccessResponse:
        """Ask Stash whether it can read the GitHub repository at `url` (Stash asks GitHub with pwlbot's token).
        Stash keeps a `readable` answer for 10 minutes and a `needs_access` answer for 30 seconds, so an invitation
        counts on a check up to 30 seconds later."""
        try:
            response = self._http.get(self._access_url, params={"url": url}, headers=self._headers(token))
        except httpx.HTTPError as exc:
            return AccessResponse(status=None, error=f"network error: {type(exc).__name__}: {exc}")
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return AccessResponse(status=response.status_code)
        error = body["error"] if isinstance(body.get("error"), str) else None
        result = body.get("result")
        if response.status_code != 200 or result not in ACCESS_RESULTS:
            return AccessResponse(status=response.status_code, error=error)
        bot = body.get("bot")
        return AccessResponse(
            status=response.status_code,
            result=result,
            bot=bot if isinstance(bot, str) else None,
        )

    def create_follow(
        self, *, url: str, reference: dict[str, str], token: str, ends_at: datetime | None = None
    ) -> StashResponse:
        """Ask Stash to follow `url`. 201 is a new follow; 200 renews the follow of the same caller, URL and
        `reference.project`: it moves the end time and starts a stopped follow again. Without `ends_at` the follow
        lasts 90 days from this call."""
        payload: dict = {"url": url, "reference": reference}
        if ends_at is not None:
            payload["ends_at"] = ends_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return self._send("POST", self._follows_url, token, json=payload)

    def get_follow(self, follow_id: str, *, token: str) -> StashResponse:
        """The current state of one follow."""
        return self._send("GET", f"{self._follows_url}/{follow_id}", token)

    def list_follows(self, url: str, *, token: str) -> StashResponse:
        """Every follow of `url`, by any caller (`follows` in the body). For a stop whose follow id Krater never
        heard back."""
        return self._send("GET", self._follows_url, token, params={"url": url})

    def stop_follow(self, follow_id: str, *, token: str) -> StashResponse:
        """Stop one follow. 200 answers the stopped follow; 403 `not_owner` and 404 `not_found` say there is
        nothing of Krater's to stop."""
        return self._send("DELETE", f"{self._follows_url}/{follow_id}", token)

    def put_result(
        self, project_id: str, *, url: str, reference: dict[str, str], files: list[dict], token: str
    ) -> StashResponse:
        """Make or replace the staff-only record of a project's results. 201 is a new record, 200 a replaced one."""
        payload = {"url": url, "reference": reference, "files": files}
        return self._send("PUT", f"{self._results_url}/{project_id}", token, json=payload, follow=False)

    def remove_result(self, project_id: str, *, token: str) -> StashResponse:
        """Remove that record. 204 is done; 404 `not_found` says there is none."""
        return self._send("DELETE", f"{self._results_url}/{project_id}", token, follow=False)

    def _send(self, method: str, url: str, token: str, *, follow: bool = True, **kwargs) -> StashResponse:
        try:
            response = self._http.request(method, url, headers=self._headers(token), **kwargs)
        except httpx.HTTPError as exc:
            return StashResponse(status=None, error=f"network error: {type(exc).__name__}: {exc}")
        return self._parse(response, follow=follow)

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _parse(response: httpx.Response, *, follow: bool) -> StashResponse:
        error = None
        archive = None
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            if isinstance(body.get("error"), str):
                error = body["error"]
            if response.status_code in (200, 201) and (
                isinstance(body.get("id"), str) or (follow and isinstance(body.get("follows"), list))
            ):
                archive = body
        retry_after = None
        header = response.headers.get("Retry-After")
        if header is not None:
            with contextlib.suppress(ValueError):
                retry_after = max(float(header), 0.0)
        return StashResponse(
            status=response.status_code,
            error=error,
            body=response.text[:2000],
            archive=None if follow else archive,
            retry_after=retry_after,
            follow=archive if follow else None,
        )

    def close(self) -> None:
        self._http.close()


__all__ = [
    "ACCESS_PATH",
    "ACCESS_RESULTS",
    "ARCHIVES_PATH",
    "FOLLOWS_PATH",
    "RESULTS_PATH",
    "AccessResponse",
    "StashClient",
    "StashResponse",
]
