"""Exception types raised by `krater.storage`.

A missing object is not an error: `head` returns `None` and `delete` does nothing.
"""

from __future__ import annotations


class StorageError(Exception):
    """Base class for every error raised by `krater.storage`."""


class StorageUnavailableError(StorageError):
    """Object storage couldn't be reached, or returned an unexpected failure."""


__all__ = ["StorageError", "StorageUnavailableError"]
