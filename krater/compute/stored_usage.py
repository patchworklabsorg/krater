"""What each project stores, for the storage quota check (`runner_api._QuotaUsage`), listed at most once per
USAGE_CACHE_SECONDS.

Listing every stored file of a project with 41,980 of them took 16.6 s in production (2026-12-14), and each upload
listed it again: one box saving its workspace and its log kept the web process busy for most of every minute, and
every page slowed down with it. A listing is now reused for USAGE_CACHE_SECONDS. Uploads that may have landed since
are still counted by their reservations (`_QuotaUsage.take`), so the quota never counts less than is stored; a file
deleted since stays counted until the next listing, unless its deleter calls `forget_stored`.
"""

from __future__ import annotations

import threading
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta

from krater.storage import ObjectStore

USAGE_CACHE_SECONDS = 600
A_MOMENT = timedelta(minutes=2)  # longer than any request takes


@dataclass
class _Listing:
    """A project's stored files and their sizes, as storage listed them from `listed_at` on."""

    listed_at: datetime
    sizes: dict[str, int]


# Per store (a test's fake store must not see another's), then per project. A web process shares it across requests.
_listings: weakref.WeakKeyDictionary[ObjectStore, dict[uuid.UUID, _Listing]] = weakref.WeakKeyDictionary()
_lock = threading.Lock()
# Who lists a project now (`keep_listed`).
_turns: weakref.WeakKeyDictionary[ObjectStore, dict[uuid.UUID, threading.Lock]] = weakref.WeakKeyDictionary()


def project_prefix(project_id: uuid.UUID) -> str:
    return f"projects/{project_id}/"


def list_sizes(store: ObjectStore, project_id: uuid.UUID) -> dict[str, int]:
    """Every stored key of the project with its size, listed now."""
    return {item.key: item.size_bytes for item in store.list_prefix(project_prefix(project_id))}


def _fits(listing: _Listing, now: datetime, seconds: float) -> bool:
    """Whether it was listed at most `seconds` before `now`. Or a moment after it, by a request that began later than
    the one that asks: that is no reason to list again. Long after it means that the clock was set back."""
    return -A_MOMENT < now - listing.listed_at < timedelta(seconds=seconds)


def cached_usage(store: ObjectStore, project_id: uuid.UUID, *, now: datetime) -> tuple[datetime, dict[str, int]]:
    """When the project was listed, and a copy of what it stored then: the last listing if it is under
    USAGE_CACHE_SECONDS old at `now`, else a new one taken at `now`."""
    with _lock:
        cached = _listings.get(store, {}).get(project_id)
        if cached is not None and _fits(cached, now, USAGE_CACHE_SECONDS):
            return cached.listed_at, dict(cached.sizes)
    # Listed outside the lock: it can take seconds, and other projects' uploads shouldn't wait for it. Two uploads of
    # one project don't list at once: each holds the project's row lock (`_QuotaUsage.take`).
    listing = _Listing(listed_at=now, sizes=list_sizes(store, project_id))
    with _lock:
        _listings.setdefault(store, {})[project_id] = listing
        return listing.listed_at, dict(listing.sizes)


def keep_listed(store: ObjectStore, project_id: uuid.UUID, *, now: datetime) -> None:
    """Lists the project again once its last listing is half as old as it may get, so that `cached_usage` has one and
    seldom lists under the project's row lock. Call it with no lock and no transaction open: it can take seconds. One
    request lists; meanwhile the others go on with the last listing, and wait when there is none."""

    def listed_within(seconds: float) -> bool:
        with _lock:
            cached = _listings.get(store, {}).get(project_id)
        return cached is not None and _fits(cached, now, seconds)

    if listed_within(USAGE_CACHE_SECONDS / 2):
        return
    with _lock:
        turn = _turns.setdefault(store, {}).setdefault(project_id, threading.Lock())
    if not turn.acquire(blocking=not listed_within(USAGE_CACHE_SECONDS)):
        return
    try:
        if not listed_within(USAGE_CACHE_SECONDS / 2):  # another request may have listed while this one waited
            listing = _Listing(listed_at=now, sizes=list_sizes(store, project_id))
            with _lock:
                _listings.setdefault(store, {})[project_id] = listing
    finally:
        turn.release()


def forget_stored(store: ObjectStore, project_id: uuid.UUID, keys: list[str]) -> None:
    """Drops deleted `keys` from the project's remembered listing, so the space they held is free at once."""
    with _lock:
        cached = _listings.get(store, {}).get(project_id)
        if cached is not None:
            for key in keys:
                cached.sizes.pop(key, None)
