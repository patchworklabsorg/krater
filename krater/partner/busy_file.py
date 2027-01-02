"""A busy source that reads each site's busy times from a file (docs/compute/partner.md "A busy source from a file").

A site uses it with `"busy_source": "krater.partner.busy_file:busy"`. Something outside Krater, which knows the
partner's calendar, writes `<code>.json` in `KRATER_PARTNER_BUSY_DIR`. So Krater holds no login for that calendar, and
still knows the busy times after a restart while the calendar is down.

The file's answer ends: at `until`, the last moment its writer looked at, or `MAX_AGE` after `fetched_at`. From then on
the site counts as busy. That moment is known in advance, so running jobs save first, as before any busy time.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from krater.config import get_settings
from krater.partner.sites import _utc

logger = logging.getLogger(__name__)

#: How long a file speaks for its site when its writer fails.
MAX_AGE = timedelta(hours=24)
#: How far ahead of Krater's clock the writer's may be.
CLOCK_SKEW = timedelta(minutes=5)


def busy(code: str, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """The busy times of the site `code` between `start` and `end`. Raises when its file can't be read or is wrong in
    any part: Krater then keeps its last answer for a while, and after that starts nothing there."""
    folder = get_settings().partner_busy_dir
    if not folder:
        raise ValueError("KRATER_PARTNER_BUSY_DIR isn't set")
    data = json.loads((Path(folder) / f"{code}.json").read_text(encoding="utf-8"))
    fetched_at = _instant(data["fetched_at"])
    if fetched_at > datetime.now(UTC) + CLOCK_SKEW:
        raise ValueError("fetched_at is in the future")
    if not isinstance(data["busy"], list) or not all(isinstance(pair, list) for pair in data["busy"]):
        raise ValueError("busy must be a list of [start, end]")  # an empty object would read as a free site
    spans = [(_instant(opens), _instant(closes)) for opens, closes in data["busy"]]
    if any(closes <= opens for opens, closes in spans):
        raise ValueError("a busy time doesn't end after it starts")
    known_until = min(_instant(data["until"]), fetched_at + MAX_AGE)
    if known_until <= datetime.now(UTC):
        logger.error("krater.partner: %s: its file of busy times is out of date, so the site is closed", code)
    if known_until < end:
        spans.append((known_until, end))
    return [span for span in spans if span[1] > start and span[0] < end]


def _instant(text: str) -> datetime:
    return _utc(datetime.fromisoformat(text))
