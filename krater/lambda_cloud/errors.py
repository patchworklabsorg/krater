"""Exception types raised by `krater.lambda_cloud`.

The same split as `krater.vast.errors`: one for "couldn't complete the round trip" (network error, timeout, a 5xx, a
429), one for "Lambda understood the request and refused it". Messages carry Lambda's `error.code` and `error.message`,
never a raw body or the API key.
"""

from __future__ import annotations

from krater.providers.errors import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRequestFailedError,
    ProviderUnavailableError,
)

#: Lambda's codes for "no machine of this type here now": no capacity, or over the account's quota (both 400).
UNAVAILABLE_CODES = frozenset({"instance-operations/launch/insufficient-capacity", "global/quota-exceeded"})
#: Lambda's codes for "no such instance".
NOT_FOUND_CODES = frozenset({"global/object-does-not-exist", "global/not-found"})


class LambdaError(ProviderError):
    """Base class for every error raised by `krater.lambda_cloud`."""


class LambdaUnavailableError(LambdaError, ProviderUnavailableError):
    """Lambda couldn't be reached, timed out, answered 5xx or rate-limited us. Safe to retry later."""


class LambdaRateLimitedError(LambdaUnavailableError, ProviderRateLimitedError):
    """Lambda answered 429 (`global/rate-limited`). `retry_after` is its `Retry-After` in seconds, when it sent one.
    Lambda allows about one request a second, and one launch every 12 seconds."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LambdaRequestFailedError(LambdaError, ProviderRequestFailedError):
    """Lambda answered and refused the request (a 4xx). `error` is Lambda's code (`global/invalid-parameters`,
    `instance-operations/launch/insufficient-capacity` ...), or Krater's own for a call Lambda has no API for."""

    def __init__(self, message: str, *, status_code: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error

    @property
    def unavailable(self) -> bool:
        return self.error in UNAVAILABLE_CODES

    @property
    def not_found(self) -> bool:
        return self.status_code == 404 or self.error in NOT_FOUND_CODES
