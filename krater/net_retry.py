"""Asking again when a DNS lookup fails for a moment.

This server's DNS servers sometimes stop answering for a few seconds. One lookup that fails then ends a whole
scheduler pass, though the provider is fine. A failed lookup is the one network error that is always safe to repeat,
even for a create: it happens before a connection exists, so nothing was sent.
"""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable

import httpx

from krater.net_errors import chain

logger = logging.getLogger(__name__)

#: Seconds to wait before the second and the third try. The system's resolver takes about 8 seconds to give up each
#: time, so the three tries cover about half a minute.
WAITS = (2.0, 4.0)
#: After the last try also failed, one try each for this long: DNS is really down, and a pass that asks about many
#: machines must not wait half a minute for each.
GIVE_UP_SECONDS = 60.0


def lookup_failed(exc: BaseException) -> bool:
    """Whether `exc` is a connection never made because the DNS lookup got no answer ("Temporary failure in name
    resolution"). An answer that the name doesn't exist is not one: asking again gives the same. The type counts too:
    a request that was sent and failed inside another error's `except` block has that error in its chain."""
    return isinstance(exc, httpx.ConnectError) and any(
        isinstance(link, socket.gaierror) and link.errno == socket.EAI_AGAIN for link in chain(exc)
    )


class LookupRetry:
    """Runs a client's requests, and repeats one whose DNS lookup got no answer. One for each client. `service` is
    for the log."""

    def __init__(
        self,
        service: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service = service
        self._sleep = sleep
        self._clock = clock
        self._gave_up_at: float | None = None

    def __call__[T](self, send: Callable[[], T]) -> T:
        for wait in self._waits():
            try:
                return self._answered(send())
            except Exception as exc:
                if not lookup_failed(exc):
                    raise
                logger.warning("the DNS lookup for %s got no answer; asking again in %g s", self._service, wait)
            self._sleep(wait)
        try:
            return self._answered(send())
        except Exception as exc:
            if lookup_failed(exc) and not self._paused():
                self._gave_up_at = self._clock()
            raise

    def _answered[T](self, answer: T) -> T:
        self._gave_up_at = None
        return answer

    def _paused(self) -> bool:
        gave_up_at = self._gave_up_at  # read once: another thread's success clears it
        return gave_up_at is not None and self._clock() - gave_up_at < GIVE_UP_SECONDS

    def _waits(self) -> tuple[float, ...]:
        return () if self._paused() else WAITS
