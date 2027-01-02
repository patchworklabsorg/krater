"""Krater's statistics (`krater.services.stats`): the page `/admin/stats`, for admins only, and one public number,
`GET /api/v1/stats/accelerator-hours`.

The public route needs no sign-in, and any website may show what it says (`Access-Control-Allow-Origin: *`). It answers
with the accelerator hours of all time and when they were counted, and nothing else: no provider, partner, project or
period. Counting reads every machine Krater ever had, so each web process counts at most once in `PUBLIC_SECONDS`.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.services import partner_usage, stats
from krater.services.actor import Actor
from krater.services.budget import format_cents
from krater.services.errors import ValidationFailed
from krater.web import charts
from krater.web.deps import require_admin
from krater.web.templates import templates

router = APIRouter()

PAGE = "/admin/stats"
PUBLIC_TOTAL = "/api/v1/stats/accelerator-hours"
PUBLIC_SECONDS = 300


class _PublicTotal:
    """The last public answer. While one request counts anew, the others get the old one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._answer: dict | None = None
        self._until = 0.0

    def clear(self) -> None:
        self._answer, self._until = None, 0.0

    def get(self, session: Session) -> dict:
        answer = self._answer
        if answer is not None and time.monotonic() < self._until:
            return answer
        if not self._lock.acquire(blocking=answer is None):
            return answer
        try:
            if self._answer is None or time.monotonic() >= self._until:
                now = datetime.now(UTC)
                hours = stats.total_accelerator_hours(session, now=now)
                self._answer = {"accelerator_hours": float(hours), "as_of": now.isoformat(timespec="seconds")}
                self._until = time.monotonic() + PUBLIC_SECONDS
            return self._answer
        finally:
            self._lock.release()


public_total = _PublicTotal()


@router.get(PUBLIC_TOTAL)
def accelerator_hours(db_session: Annotated[Session, Depends(get_session)]):
    """The accelerator hours Krater's projects have used in all. Public."""
    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": f"public, max-age={PUBLIC_SECONDS}"}
    return JSONResponse(public_total.get(db_session), headers=headers)


def hours_text(hours: Decimal) -> str:
    """ "1,234.5", and "<0.1" for a machine that ran a moment."""
    return "<0.1" if 0 < hours < Decimal("0.05") else f"{hours:,.1f}"


def span_text(seconds: int | None) -> str:
    """A typical wait, in the largest unit that says something: "40 seconds", "12 minutes", "3.5 hours", "2.1 days"."""
    if seconds is None:
        return "None yet"
    for size, unit in ((86_400, "day"), (3_600, "hour"), (60, "minute")):
        if seconds >= size:
            count = f"{seconds / size:.1f}".removesuffix(".0") if size > 60 else str(round(seconds / size))
            return f"{count} {unit}" + ("" if count == "1" else "s")
    return f"{seconds} second" + ("" if seconds == 1 else "s")


def change_text(now: Decimal | int, before: Decimal | int) -> str:
    """How `now` compares with the days before: "12% more", "3% less", "none before"."""
    if now == before:
        return "same as before"
    if before <= 0 or now < 0:
        return "none before" if before == 0 else "less than nothing before"
    percent = round(100 * (now - before) / before)
    if percent == 0:
        return "about the same as before"
    return f"{abs(percent):,}% {'more' if percent > 0 else 'less'} than before"


def _day(on: date) -> str:
    return f"{on:%b} {on.day}"


def _bucket_labels(bucket: stats.Period, *, by_day: bool) -> tuple[str, str]:
    """The long label, for the tooltip and the table, and the short one under the bars."""
    if by_day:
        return f"{_day(bucket.first)}, {bucket.first.year}", _day(bucket.first)
    return f"{bucket.first:%B %Y}", f"{bucket.first:%b} ’{bucket.first:%y}"


def _axis_number(value: float) -> str:
    """Short, so it fits left of the bars: "0.5", "800", "1.5k", "2M"."""
    for size, unit in ((1_000_000, "M"), (1_000, "k")):
        if abs(value) >= size:
            return f"{value / size:g}{unit}"
    return f"{round(value, 6):g}"


def _axis_dollars(cents: float) -> str:
    return ("-$" if cents < 0 else "$") + _axis_number(abs(cents) / 100)


@router.get(PAGE)
def stats_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    query = request.query_params
    choice = query.get("range", stats.DEFAULT_RANGE)
    if choice not in stats.RANGES:
        choice = stats.DEFAULT_RANGE
    now = datetime.now(UTC)
    began = stats.first_day(db_session, now=now)
    first, last, error = query.get("from", ""), query.get("to", ""), None
    try:
        chosen = stats.period(choice, began=began, now=now, first=first, last=last)
    except ValidationFailed as exc:
        error = exc.errors["dates"]
        choice = stats.DEFAULT_RANGE
        chosen = stats.period(choice, began=began, now=now)
    found = stats.read(db_session, actor, chosen, began=began, now=now, all_time=choice == "all")

    labels = [_bucket_labels(each.period, by_day=chosen.by_day) for each in found.buckets]
    per = "day" if chosen.by_day else "month"

    def chart(title: str, value, text, tick) -> dict:
        bars = [
            (long, short, float(value(each)), text(value(each)))
            for (long, short), each in zip(labels, found.buckets, strict=True)
        ]
        return {"title": title, "svg": charts.bar_chart_svg(bars, title=f"{title} per {per}", tick=tick)}

    return templates.TemplateResponse(
        request,
        "admin/stats.html",
        {
            "ranges": stats.RANGES,
            "choice": choice,
            "chosen": chosen,
            "error": error,
            "first": first if error else chosen.first.isoformat(),
            "last": last if error else chosen.last.isoformat(),
            "period_text": f"{_bucket_labels(chosen, by_day=True)[0]} to "
            f"{_bucket_labels(stats.Period(chosen.last, chosen.last), by_day=True)[0]}",
            "began": began,
            "stats": found,
            "per": per,
            "rows": [(long, each) for (long, _), each in zip(labels, found.buckets, strict=True)],
            "charts": [
                chart("Accelerator hours", lambda b: b.accelerator_hours, hours_text, _axis_number),
                chart("Dollars granted", lambda b: b.granted_cents, format_cents, _axis_dollars),
                chart("Dollars spent", lambda b: b.cash_cents, format_cents, _axis_dollars),
                chart("Worth of donated and credit compute", lambda b: b.donated_cents, format_cents, _axis_dollars),
            ],
            "site_names": partner_usage.names(db_session),
            "public_path": PUBLIC_TOTAL,
            "hours_text": hours_text,
            "span_text": span_text,
            "change_text": change_text,
        },
    )
