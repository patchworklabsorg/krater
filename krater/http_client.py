"""The `httpx.Client` Krater's API clients use when a caller doesn't give one."""

from __future__ import annotations

from urllib.request import getproxies

import httpx


def api_client(*, timeout_seconds: float, connect_retries: int = 2) -> httpx.Client:
    """A client that tries a connection it couldn't open again, up to `connect_retries` times.

    The production host's DNS drops out for a few seconds several times a day, and each drop cost a whole scheduler
    pass. Only opening the connection is retried, never a request that was sent, so nothing can happen twice."""
    # A transport of our own makes httpx ignore HTTPS_PROXY, so where one is set the default stays.
    transport = None if getproxies() else httpx.HTTPTransport(retries=connect_retries)
    return httpx.Client(timeout=timeout_seconds, transport=transport)


__all__ = ["api_client"]
