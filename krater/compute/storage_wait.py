"""A question to storage with an end to the waiting."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future


def within[T](seconds: float, ask: Callable[[], T]) -> T:
    """What `ask` answers, or `TimeoutError` after `seconds`. S3's own limits come to minutes, and who asks here has
    others waiting (a scheduler pass is every project's); the thread ends by itself at those."""
    answer: Future[T] = Future()

    def work() -> None:
        try:
            answer.set_result(ask())
        except BaseException as exc:  # noqa: BLE001 - it is raised in the caller
            answer.set_exception(exc)

    threading.Thread(target=work, name="storage", daemon=True).start()
    return answer.result(timeout=seconds)
