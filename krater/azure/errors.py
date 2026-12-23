"""Exception types raised by `krater.azure`.

The same split as `krater.vast.errors`: one for "couldn't complete the round trip" (network error, timeout, a 5xx, a
429, an operation already under way), one for "Azure understood the request and refused it". Messages carry Azure's
own `error.code` and `error.message`, never a raw body, a token or the client secret.
"""

from __future__ import annotations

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
        return self.error in NO_CAPACITY_CODES or (self.error == NOT_ALLOWED and "quota" in str(self).lower())
