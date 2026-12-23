"""Exception types raised by `krater.azure`.

The same split as `krater.vast.errors`: one for "couldn't complete the round trip" (network error, timeout, a 5xx, a
429, an operation already under way), one for "Azure understood the request and refused it". Messages carry Azure's
own `error.code` and `error.message`, never a raw body, a token or the client secret.
"""

from __future__ import annotations

import json
from typing import Any

from krater.providers.errors import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRequestFailedError,
    ProviderUnavailableError,
)

#: Azure's codes for "no machine of this size here now": no capacity, or a quota that is used up.
#: From Microsoft's troubleshooting pages, not yet seen live (docs/compute/azure.md, "Errors").
NO_CAPACITY_CODES = frozenset(
    {
        "SkuNotAvailable",
        "AllocationFailed",
        "ZonalAllocationFailed",
        "OverconstrainedAllocationRequest",
        "OverconstrainedZonalAllocationRequest",
        "QuotaExceeded",
    }
)
#: Compute's own code for "this would exceed the vCPU quota", and for refusals of other kinds.
NOT_ALLOWED = "OperationNotAllowed"
#: How deep an error may nest before Krater stops reading.
MAX_DEPTH = 8


def no_capacity(code: str | None, message: str) -> bool:
    """Whether Azure's `code` and `message` say "no machine of this size here now". The same answer for a create that
    is refused at once and for one that fails a minute later."""
    return code in NO_CAPACITY_CODES or (code == NOT_ALLOWED and "quota" in message.lower())


def reason(error: Any) -> tuple[str | None, str]:
    """The code and message in Azure's `error` object that say most: a lack of capacity wherever it stands, else the
    first innermost one. An outer error's `details` hold the inner ones, and an inner error may also come as JSON text
    in `message`."""
    leaves: list[tuple[str | None, str]] = []

    def read(error: Any, depth: int) -> bool:
        if not isinstance(error, dict) or depth > MAX_DEPTH:
            return False
        code = error["code"] if isinstance(error.get("code"), str) else None
        message = error["message"] if isinstance(error.get("message"), str) else ""
        details = error.get("details")
        inner = list(details) if isinstance(details, list) else []
        if message.lstrip().startswith("{"):
            try:
                text = json.loads(message)
            except ValueError:
                text = None
            if isinstance(text, dict):
                inner.append(text.get("error", text))
        # A list, so that every one is read.
        if not any([read(each, depth + 1) for each in inner]):
            if code is None:
                return False
            leaves.append((code, message))
        return True

    read(error, 0)
    return next((leaf for leaf in leaves if no_capacity(*leaf)), leaves[0] if leaves else (None, ""))


class AzureError(ProviderError):
    """Base class for every error raised by `krater.azure`."""


class AzureUnavailableError(AzureError, ProviderUnavailableError):
    """Azure couldn't be reached, timed out, answered 5xx, rate-limited us, or had another operation under way on
    the resource. Safe to retry later. `not_done`: the request certainly made no machine."""

    def __init__(self, message: str, *, not_done: bool = False) -> None:
        super().__init__(message)
        self.not_done = not_done


class AzureRateLimitedError(AzureUnavailableError, ProviderRateLimitedError):
    """Azure answered 429. `retry_after` is its `Retry-After` in seconds, when it sent one."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class AzureRequestFailedError(AzureError, ProviderRequestFailedError):
    """Azure answered and refused the request (a 4xx). `error` is the most specific code Azure gave: a deployment's
    preflight refusal is `InvalidTemplateDeployment` with the real reason (`QuotaExceeded`) nested in its details."""

    def __init__(self, message: str, *, status_code: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error

    @property
    def unavailable(self) -> bool:
        return no_capacity(self.error, str(self))
