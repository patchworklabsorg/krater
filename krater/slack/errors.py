"""Exception types raised by `krater.slack`.

Callers branch on these two, mirroring `krater.weave.errors`: one for
"couldn't even reach or complete the round trip with Slack" (network error, timeout), one for "Slack
was reached and understood the request, but it failed" (an API error we can't treat as a harmless,
already-in-that-state retry, e.g. `already_in_channel`/`already_archived`/`name_taken`).
"""

from __future__ import annotations


class SlackError(Exception):
    """Base class for every error raised by `krater.slack`."""


class SlackUnavailableError(SlackError):
    """Slack couldn't be reached at all: a network error or a timeout."""


class SlackRequestFailedError(SlackError):
    """Slack was reached and understood the request, but it failed. Carries Slack's own error code/
    message so callers (and the worker's retry logic) can show or reason about it.

    `code` is that error code, when there is one. `refused` is `True` only when Slack clearly did nothing: not for a
    5xx or an error like `internal_error`, after which part of the request may still have happened."""

    def __init__(self, *args: object, code: str | None = None, refused: bool = False) -> None:
        super().__init__(*args)
        self.code = code
        self.refused = refused


class SlackChannelMissingError(SlackRequestFailedError):
    """Slack has no such channel for Krater's app: someone deleted it, or removed the app from it (Slack answers
    `channel_not_found` for both). Asking again never helps; a new channel does."""


__all__ = ["SlackChannelMissingError", "SlackError", "SlackRequestFailedError", "SlackUnavailableError"]
