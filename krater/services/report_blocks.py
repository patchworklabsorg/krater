"""The pieces of a monthly report: the month it covers, and its text as plain blocks.

Krater sends Weave words, never HTML, and Weave lays them out in its own email. The limits are Weave's
(docs/weave-integration.md "Monthly reports"), so what a member typed is cut here rather than refused there."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

#: Reports go out on the 1st at 10:00 here, summer and winter.
SEND_ZONE = ZoneInfo("America/New_York")
SEND_AT = time(10)

MAX_BLOCKS = 300
MAX_TEXT = 6_000
MAX_LINE = 300
MAX_VALUE = 500
MAX_ITEMS = 100
MAX_SUBJECT = 150


@dataclass(frozen=True, order=True)
class Month:
    """A calendar month in UTC, as Krater's records and the partner pages count them."""

    first: date

    @classmethod
    def of(cls, at: datetime) -> Month:
        return cls(at.astimezone(UTC).date().replace(day=1))

    @classmethod
    def parse(cls, text: str) -> Month | None:
        """`2027-01`, or `None` for anything else."""
        try:
            return cls(datetime.strptime(text, "%Y-%m").date()) if len(text) == 7 else None
        except ValueError:
            return None

    @property
    def start(self) -> datetime:
        return datetime.combine(self.first, time(), tzinfo=UTC)

    @property
    def next(self) -> Month:
        return Month((self.first + timedelta(days=32)).replace(day=1))

    @property
    def previous(self) -> Month:
        return Month((self.first - timedelta(days=1)).replace(day=1))

    @property
    def end(self) -> datetime:
        """The first moment after it."""
        return self.next.start

    @property
    def last_day(self) -> date:
        return self.next.first - timedelta(days=1)

    @property
    def send_at(self) -> datetime:
        """When its reports go out: 10:00 Eastern on the 1st of the next month."""
        return datetime.combine(self.next.first, SEND_AT, tzinfo=SEND_ZONE).astimezone(UTC)

    @property
    def label(self) -> str:
        return f"{self.first:%B %Y}"

    @property
    def key(self) -> str:
        return f"{self.first:%Y-%m}"


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def line(text: str, limit: int = MAX_LINE) -> str:
    return clip(" ".join(text.split()), limit)


def dollars(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def count(number: int, noun: str, plural: str | None = None) -> str:
    return f"{number:,} {noun if number == 1 else plural or noun + 's'}"


def day(at: date) -> str:
    """`January 14`: the year is the report's."""
    return f"{at:%B} {at.day}"


@dataclass
class Report:
    """A report being written. Empty text and empty lists add nothing."""

    subject: str
    blocks: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.subject = line(self.subject, MAX_SUBJECT)

    def _add(self, block: dict) -> None:
        # One short of the limit, for the line that says there was more.
        if len(self.blocks) < MAX_BLOCKS - 1:
            self.blocks.append(block)
        elif len(self.blocks) == MAX_BLOCKS - 1:
            self.blocks.append({"type": "text", "text": "This report was too long to send in full."})

    def heading(self, text: str) -> None:
        self._add({"type": "heading", "text": line(text)})

    def text(self, text: str) -> None:
        if text.strip():
            self._add({"type": "text", "text": clip(text, MAX_TEXT)})

    def quote(self, text: str, by: str) -> None:
        if text.strip():
            self._add({"type": "quote", "text": clip(text, MAX_TEXT), "by": line(by)})

    def facts(self, items: list[tuple[str, str]]) -> None:
        kept = [{"label": line(label), "value": line(value, MAX_VALUE)} for label, value in items if value.strip()]
        if kept:
            self._add({"type": "facts", "items": kept[:MAX_ITEMS]})

    def list(self, items: list[str], *, more: str = "And {} more.") -> None:
        kept = [line(item, MAX_VALUE) for item in items if item.strip()]
        if len(kept) > MAX_ITEMS:
            kept = [*kept[: MAX_ITEMS - 1], more.format(len(kept) - MAX_ITEMS + 1)]
        if kept:
            self._add({"type": "list", "items": kept})

    def link(self, text: str, url: str) -> None:
        self._add({"type": "link", "text": line(text), "url": url})


def digest(subject: str, blocks: list) -> str:
    """Names exactly this text, so an approval can't cover words the admin didn't read."""
    return hashlib.sha256(json.dumps([subject, blocks], sort_keys=True).encode()).hexdigest()
