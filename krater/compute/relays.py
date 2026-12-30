"""Which server of the relay a job on a partner machine uses, when the relay has more than one (docs/compute/partner.md
"More than one server for the relay").

An admin sets a share for each server (`ComputeProviderSettings.relay_shares`), in the order of the machines' own
settings. Not set, the default: each job uses the first server and no other.
"""

from __future__ import annotations

import uuid

#: The most servers a machine's settings can name (`maxRelays` in runner/agentconfig.go).
MOST = 4


def order(shares: list[int] | None, servers: int) -> list[int] | None:
    """The numbers of a machine's servers, the one with the biggest share first. `None`: only the first server.
    `servers` is how many the machine's agent knows."""
    known = (shares or [])[:servers]
    if servers < 2 or not any(known):
        return None
    return sorted(range(len(known)), key=lambda number: -known[number])


def for_job(shares: list[int] | None, servers: int, key: uuid.UUID) -> list[int] | None:
    """`order` for the job with this `key`: the first is drawn by the shares, always the same one for the same job, and
    the others take over if it stops answering."""
    others = order(shares, servers)
    if others is None:
        return None
    known = shares[:servers]
    drawn = key.int % sum(known)
    for number, share in enumerate(known):
        if drawn < share:
            return [number, *(other for other in others if other != number)]
        drawn -= share
    raise AssertionError("the shares add up to their sum")


def parse(text: str) -> list[int] | None:
    """ "70, 30" as the servers' shares, and blank as `None`. Raises `ValueError`."""
    if not text.strip():
        return None
    shares = [int(part) for part in text.split(",") if part.strip().isdecimal() and len(part.strip()) <= 3]
    if len(shares) != len(text.split(",")) or not fine(shares):
        raise ValueError("Not shares.")
    return shares


def fine(shares: list[int]) -> bool:
    return 2 <= len(shares) <= MOST and all(0 <= share <= 100 for share in shares) and any(shares)


__all__ = ["MOST", "fine", "for_job", "order", "parse"]
