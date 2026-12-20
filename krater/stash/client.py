"""`StashClient`: `POST {KRATER_STASH_URL}/api/v1/archives`, `GET .../archives/{id}` and `GET .../api/v1/access`.

The client only reports what Stash answered. What an answer means (archived, retry, failed) is decided in
`krater.stash.sender`, and for an access check in `krater.stash.access`. See Stash's `docs/api.md` for the contract.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

import httpx

ARCHIVES_PATH = "/api/v1/archives"
ACCESS_PATH = "/api/v1/access"

#: The `result` values of `GET /api/v1/access`.
ACCESS_RESULTS = frozenset({"readable", "needs_access", "not_checked"})


@dataclass(frozen=True)
class StashResponse:
    """What came back for one request. `status` is `None` when Stash didn't answer (a network error).
    `archive` is the archive object from a 200 or 201 body, else `None`."""

    status: int | None
    error: str | None = None  # Stash's `error` key, or a description of the network error
    body: str = ""
    archive: dict | None = None
    retry_after: float | None = None  # the `Retry-After` header of a 429, in seconds


@dataclass(frozen=True)
class AccessResponse:
    """What came back for one access check. `status` is `None` when Stash didn't answer (a network error).
    `result` is Stash's `result` (`readable`, `needs_access` or `not_checked`) from a 200 body, else `None`."""

    status: int | None
    result: str | None = None
    bot: str | None = None  # the GitHub account Stash reads with, such as `pwlbot`
    hint: str | None = None  # Stash's sentence for a person; it speaks to a Stash user
    error: str | None = None  # Stash's `error` key, or a description of the network error


class StashClient:
    """Talks to Stash's archive API. `http_client` is injectable for tests (`httpx.MockTransport`)."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 10.0, http_client: httpx.Client | None = None):
        self._url = f"{base_url.rstrip('/')}{ARCHIVES_PATH}"
        self._access_url = f"{base_url.rstrip('/')}{ACCESS_PATH}"
        self._http = http_client if http_client is not None else httpx.Client(timeout=timeout_seconds)

    def create_archive(self, *, url: str, note: str, reference: dict[str, str], token: str) -> StashResponse:
        """Ask Stash to archive `url`. 201 is a new archive; 200 means the same submission and URL were archived
        before (Stash answers with that archive)."""
        payload = {"url": url, "note": note, "reference": reference}
        try:
            response = self._http.post(self._url, json=payload, headers=self._headers(token))
        except httpx.HTTPError as exc:
            return StashResponse(status=None, error=f"network error: {type(exc).__name__}: {exc}")
        return self._parse(response)

    def get_archive(self, archive_id: str, *, token: str) -> StashResponse:
        """The current state of one archive."""
        try:
            response = self._http.get(f"{self._url}/{archive_id}", headers=self._headers(token))
        except httpx.HTTPError as exc:
            return StashResponse(status=None, error=f"network error: {type(exc).__name__}: {exc}")
        return self._parse(response)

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
        bot, hint = body.get("bot"), body.get("hint")
        return AccessResponse(
            status=response.status_code,
            result=result,
            bot=bot if isinstance(bot, str) else None,
            hint=hint if isinstance(hint, str) else None,
        )

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _parse(response: httpx.Response) -> StashResponse:
        error = None
        archive = None
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            if isinstance(body.get("error"), str):
                error = body["error"]
            if response.status_code in (200, 201) and isinstance(body.get("id"), str):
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
            archive=archive,
            retry_after=retry_after,
        )

    def close(self) -> None:
        self._http.close()


__all__ = ["ACCESS_PATH", "ACCESS_RESULTS", "ARCHIVES_PATH", "AccessResponse", "StashClient", "StashResponse"]
