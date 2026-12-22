"""Exception types raised by `krater.vast`.

Callers branch on these the same way as `krater.slack.errors`: one for "couldn't complete the round trip"
(network error, timeout, a 5xx, a 429), one for "Vast understood the request and refused it". Messages carry
Vast's own `error`/`msg` fields, never a raw response body: a create response holds the new instance's own API
key, so bodies are not safe to log.
"""

from __future__ import annotations

from datetime import datetime

from krater.providers.errors import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRequestFailedError,
    ProviderSearchQuotaError,
    ProviderUnavailableError,
)

#: Vast's error code for an offer it can't rent out now.
NO_SUCH_ASK = "no_such_ask"
#: Vast's 400 for an offer whose GPU someone else already rents ("error 400/3763: GPU conflict: requesting already
#: rented gpus {205411}", seen live 2026-11-19): the offer was still listed, so the next pass asked for it again.
GPU_CONFLICT = "gpu conflict"


class VastError(ProviderError):
    """Base class for every error raised by `krater.vast`."""


class VastUnavailableError(VastError, ProviderUnavailableError):
    """Vast couldn't be reached, timed out, answered 5xx, or rate-limited us (429). Safe to retry later.
    `not_done`: the request certainly did nothing (it was never sent, or was turned away unread), so even a create can
    be sent again."""

    def __init__(self, message: str, *, not_done: bool = False) -> None:
        super().__init__(message)
        self.not_done = not_done


class VastRateLimitedError(VastUnavailableError, ProviderRateLimitedError):
    """Vast answered 429. Back off before the next call, for `retry_after` seconds when Vast said so."""

    def __init__(self, message: str, *, retry_after: float | None = None, not_done: bool = False) -> None:
        super().__init__(message, not_done=not_done)
        self.retry_after = retry_after


class VastSearchQuotaError(VastRateLimitedError, ProviderSearchQuotaError):
    """Vast's daily quota of search rows is used up (429 `search_quota_exceeded`): no search works until
    `reset_at`. Other calls (listing, creating, destroying) still do."""

    def __init__(self, message: str, *, reset_at: datetime) -> None:
        super().__init__(message)
        self.reset_at = reset_at


class VastRequestFailedError(VastError, ProviderRequestFailedError):
    """Vast answered and refused the request (a 4xx, or a 200 with `success: false`). `error` is Vast's
    machine-readable code (`invalid_args`, `no_such_instance`, ...) when it sent one."""

    def __init__(self, message: str, *, status_code: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error

    @property
    def may_have_happened(self) -> bool:
        # A 200 that says `success: false`: Vast has rented the machine anyway (staging, 2026-10-11).
        return self.status_code is not None and 200 <= self.status_code < 300

    @property
    def unavailable(self) -> bool:
        # Vast's create reference gives this as 410 `no_such_ask`, and as 404 `invalid_args` with "no_such_ask" in the
        # message; live, it also answers a 400 "GPU conflict" when the offer's GPU is already rented. Any of them
        # counts.
        said = str(self)
        return (
            self.status_code == 410 or self.error == NO_SUCH_ASK or NO_SUCH_ASK in said or GPU_CONFLICT in said.lower()
        )


class VastRedirectError(VastRequestFailedError):
    """Vast answered with a redirect. On Vast's REST API that means a path without its trailing slash: the
    redirect is a 308 and **the request did nothing** (not even a DELETE). Always a bug in this package."""

    @property
    def may_have_happened(self) -> bool:
        return False
