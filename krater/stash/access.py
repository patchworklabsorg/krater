"""The repository access check: before Krater takes a GitHub repository link, it asks Stash whether Stash can read
it (Stash reads private repositories as pwlbot). See `docs/stash-integration.md`, "The access check at submit".

The check fails open. Krater refuses a link only when Stash answers `needs_access`. When Stash is not set up
(`KRATER_STASH_URL` blank), Weave gives no token, Stash doesn't answer in time (`KRATER_STASH_ACCESS_TIMEOUT_SECONDS`),
or Stash answers anything but 200 (a 5xx, a 429, a 401 ...), or anything else goes wrong, the link is taken unchecked:
the archive tells the team later. A submission never fails because Stash or GitHub is down.

Stash allows 20 access checks a minute per token, so Krater asks once per submit, never on a draft save. The call is
synchronous: an `async` route runs it in the thread pool, so it never holds the event loop.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from krater.config import Settings
from krater.stash.client import StashClient
from krater.weave import WeaveClient, WeaveUnavailableError

logger = logging.getLogger(__name__)

READABLE = "readable"
NEEDS_ACCESS = "needs_access"
NOT_CHECKED = "not_checked"

#: The connect timeout of the access check. The other phases get `KRATER_STASH_ACCESS_TIMEOUT_SECONDS`.
CONNECT_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class Access:
    """Stash's answer for one URL. `bot` is the GitHub account to invite (`pwlbot`), or `None` when Stash has no
    GitHub token (then it reads public repositories only) or Krater couldn't ask."""

    result: str
    bot: str | None = None


UNCHECKED = Access(NOT_CHECKED)


class AccessChecker:
    """Answers an `Access` for a URL. One instance serves one request: it keeps its answers, and stops asking Stash
    for the rest of the request after the first failure."""

    def __init__(self, settings: Settings, weave_client: WeaveClient, *, client: StashClient | None = None) -> None:
        self._settings = settings
        self._weave = weave_client
        self._client = client
        self._own_client = client is None
        self._answers: dict[str, Access] = {}
        self._given_up = not settings.stash_url

    def result(self, url: str) -> Access:
        """What Stash says about `url`, or `UNCHECKED` when Krater couldn't ask."""
        if url not in self._answers:
            self._answers[url] = self._ask(url)
        return self._answers[url]

    def _ask(self, url: str) -> Access:
        if self._given_up:
            return UNCHECKED
        try:
            token = self._weave.stash_token()
        except WeaveUnavailableError:
            return self._give_up("no `stash` token from Weave")
        except Exception as exc:  # noqa: BLE001 -- fail open: nothing in this check may block a submission
            return self._give_up("getting the `stash` token failed (%s)", type(exc).__name__)
        try:
            response = self._stash_client().check_access(url, token=token)
        except Exception as exc:  # noqa: BLE001 -- an invalid URL, a bad setting: take the link unchecked
            # The type only: an exception's text could carry the request and its Authorization header.
            return self._give_up("the call failed (%s)", type(exc).__name__)
        if response.status == 200 and response.result is not None:
            return Access(response.result, response.bot)
        if response.status == 401:
            self._weave.invalidate_stash_token()
        return self._give_up("Stash answered %s (%s)", response.status, response.error)

    def _give_up(self, reason: str, *args) -> Access:
        # Never log the token.
        logger.warning("stash access check skipped, the link is taken unchecked: " + reason, *args)
        self._given_up = True
        return UNCHECKED

    def _stash_client(self) -> StashClient:
        if self._client is None:
            # httpx applies a timeout to each phase (connect, read ...), so connecting gets its own short one.
            timeout = httpx.Timeout(self._settings.stash_access_timeout_seconds, connect=CONNECT_TIMEOUT_SECONDS)
            self._client = StashClient(self._settings.stash_url, http_client=httpx.Client(timeout=timeout))
        return self._client

    def close(self) -> None:
        if self._own_client and self._client is not None:
            self._client.close()


__all__ = ["NEEDS_ACCESS", "NOT_CHECKED", "READABLE", "UNCHECKED", "Access", "AccessChecker"]
