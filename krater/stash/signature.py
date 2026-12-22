"""Verifying `X-Stash-Signature` on Stash's events (`POST /stash/events`).

See Stash's `docs/api.md` "Verify an event": the signature is `sha256=` and the hex HMAC-SHA256 of
`<timestamp>.<raw request body>`, keyed by the secret Krater and Stash share, compared in constant time. A timestamp far
from now is refused, so a captured request can't be sent again later.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time

#: Stash's contract: refuse a timestamp more than 5 minutes from now, in either direction.
MAX_TIMESTAMP_SKEW_SECONDS = 60 * 5

_TIMESTAMP = re.compile(r"[0-9]{1,12}")


def verify_stash_signature(*, secret: str, timestamp: str | None, body: bytes, signature: str | None) -> bool:
    """Whether `signature` (the `X-Stash-Signature` header) checks out for `body` and `timestamp` (the
    `X-Stash-Timestamp` header). `False` for anything missing, malformed, too old or too new: the caller doesn't say
    why."""
    if not secret or not timestamp or not signature:
        return False
    if _TIMESTAMP.fullmatch(timestamp) is None:
        return False
    if abs(int(time.time()) - int(timestamp)) > MAX_TIMESTAMP_SKEW_SECONDS:
        return False
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    # Bytes: `compare_digest` raises on a `str` that isn't ASCII, and the header is whatever the caller sent.
    return hmac.compare_digest(f"sha256={digest}".encode(), signature.encode())


__all__ = ["MAX_TIMESTAMP_SKEW_SECONDS", "verify_stash_signature"]
