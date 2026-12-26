"""`krater.lambda_cloud`: the only place that talks to Lambda's GPU cloud (docs/compute/lambda.md). Not `krater.lambda`,
which Python can't import (`lambda` is a keyword); the provider's name in settings is `lambda`.

Nothing outside this package knows Lambda's URLs or wire shapes. Only Krater's worker calls `get_lambda_client`: the
account's API key (`KRATER_LAMBDA_API_KEY_FILE`) never reaches the portal or a member's machine.

Registered as the provider `lambda` (`krater.providers`), with its launch in `krater.lambda_cloud.launch`; off until
`KRATER_COMPUTE_PROVIDERS` names it.
"""

from __future__ import annotations

import logging
from pathlib import Path

from krater.config import Settings, get_settings
from krater.lambda_cloud.client import LambdaClient
from krater.lambda_cloud.errors import (
    LambdaError,
    LambdaRateLimitedError,
    LambdaRequestFailedError,
    LambdaUnavailableError,
)
from krater.lambda_cloud.fake import FakeLambda
from krater.lambda_cloud.types import InstanceType, LambdaInstance, LaunchRequest

logger = logging.getLogger(__name__)

__all__ = [
    "FakeLambda",
    "InstanceType",
    "LambdaClient",
    "LambdaError",
    "LambdaInstance",
    "LambdaRateLimitedError",
    "LambdaRequestFailedError",
    "LambdaUnavailableError",
    "LaunchRequest",
    "build_lambda_client",
    "get_lambda_client",
]


def _read_api_key(settings: Settings) -> str:
    if settings.lambda_api_key_file:
        try:
            return Path(settings.lambda_api_key_file).read_text(encoding="utf-8").strip()
        except OSError:
            logger.warning("krater.lambda: could not read KRATER_LAMBDA_API_KEY_FILE")
            return ""
    return settings.lambda_api_key.strip()


def _live(settings: Settings, api_key: str) -> LambdaClient:
    return LambdaClient(
        api_key,
        ssh_key_name=settings.lambda_ssh_key_name,
        regions=tuple(settings.lambda_regions),
        base_url=settings.lambda_api_url,
        timeout_seconds=settings.lambda_timeout_seconds,
    )


def build_lambda_client(settings: Settings) -> LambdaClient | None:
    """A client for `settings`, or `None` when Krater has no usable Lambda account: live mode without a key or an SSH
    key name, or the fake in production (fake machines must never land in production's tables)."""
    if settings.lambda_mode == "fake":
        if settings.env == "production":
            return None
        return FakeLambda().client(regions=tuple(settings.lambda_regions))
    api_key = _read_api_key(settings)
    if not api_key or not settings.lambda_ssh_key_name:
        return None
    return _live(settings, api_key)


#: The worker's client and the key it was built with, so a rotated key takes effect without a restart.
_cached: tuple[str, LambdaClient] | None = None


def get_lambda_client() -> LambdaClient | None:
    """The worker's client (see `build_lambda_client`). The fake is built once, so it keeps its state in dev."""
    global _cached
    settings = get_settings()
    if settings.lambda_mode == "fake":
        if _cached is None or _cached[0] != "fake":
            client = build_lambda_client(settings)
            if client is None:
                return None
            _cached = ("fake", client)
        return _cached[1]
    api_key = _read_api_key(settings)
    if not api_key and settings.lambda_ssh_key_name and _cached is not None and _cached[0] != "fake":
        # Seconds of a file being replaced, or a disk error: without a client the running machines go unwatched.
        logger.error("krater.lambda: the Lambda API key can't be read; going on with the one read before")
        return _cached[1]
    if not api_key or not settings.lambda_ssh_key_name:
        logger.error("krater.lambda: KRATER_LAMBDA_MODE=live without a readable API key and an SSH key name")
        _cached = None
        return None
    key = f"{api_key}\n{settings.lambda_ssh_key_name}\n{','.join(settings.lambda_regions)}"
    if _cached is None or _cached[0] != key:
        _cached = (key, _live(settings, api_key))
    return _cached[1]
