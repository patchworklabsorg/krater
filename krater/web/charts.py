"""Server-rendered SVG charts. No chart library: the page works without JavaScript, and `static/js/price-chart.js`
adds the hover layer.

The price chart answers one question for a member choosing a target price: what does this GPU cost, and how often is
it cheap? It draws the cheapest offer as a line and the typical range (10th to 50th percentile of offers) as a band
in the same hue, so a target can be read off against both.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape

WIDTH, HEIGHT = 720, 260
PAD_LEFT, PAD_RIGHT, PAD_TOP, PAD_BOTTOM = 56, 16, 12, 28


@dataclass(frozen=True)
class PricePoint:
    at: datetime
    min_microusd: int
    p10_microusd: int
    median_microusd: int


def _dollars(microusd: int | float) -> str:
    return f"${Decimal(int(microusd)) / Decimal(1_000_000):.3f}"


def _nice_step(span: float) -> float:
    raw = span / 4
    for step in (0.001, 0.002, 0.005, 0.01, 0.02, 0.025, 0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10):
        if step * 1_000_000 >= raw:
            return step * 1_000_000
    return raw


def price_chart_svg(points: list[PricePoint], *, title: str) -> str:
    """An accessible SVG: the min line, the p10-median band, a recessive grid, axis labels, and per-point data for
    the hover layer. Empty string when there are fewer than two points."""
    if len(points) < 2:
        return ""
    t0, t1 = points[0].at.timestamp(), points[-1].at.timestamp()
    low = min(p.min_microusd for p in points)
    high = max(p.median_microusd for p in points)
    step = _nice_step(max(high - low, 1))
    y_min = max(0.0, (low // step) * step)
    y_max = (high // step + 1) * step
    plot_w, plot_h = WIDTH - PAD_LEFT - PAD_RIGHT, HEIGHT - PAD_TOP - PAD_BOTTOM

    def x(t: float) -> float:
        return PAD_LEFT + (t - t0) / max(t1 - t0, 1) * plot_w

    def y(v: float) -> float:
        return PAD_TOP + (1 - (v - y_min) / (y_max - y_min)) * plot_h

    grid = []
    value = y_min
    while value <= y_max + 1e-9:
        gy = y(value)
        grid.append(
            f'<line class="chart__grid" x1="{PAD_LEFT}" x2="{WIDTH - PAD_RIGHT}" y1="{gy:.1f}" y2="{gy:.1f}"/>'
            f'<text class="chart__tick" x="{PAD_LEFT - 6}" y="{gy + 4:.1f}" text-anchor="end">{_dollars(value)}</text>'
        )
        value += step
    days = []
    seen = set()
    for p in points:
        label = p.at.strftime("%a %d")
        if label not in seen:
            seen.add(label)
            days.append(
                f'<text class="chart__tick" x="{x(p.at.timestamp()):.1f}" y="{HEIGHT - 8}" text-anchor="middle" '
                f'data-local="weekday" data-at="{p.at.isoformat()}">{escape(label)}</text>'
            )
    band_top = " ".join(f"{x(p.at.timestamp()):.1f},{y(p.median_microusd):.1f}" for p in points)
    band_bottom = " ".join(f"{x(p.at.timestamp()):.1f},{y(p.p10_microusd):.1f}" for p in reversed(points))
    line = " ".join(f"{x(p.at.timestamp()):.1f},{y(p.min_microusd):.1f}" for p in points)
    data = "|".join(
        f"{x(p.at.timestamp()):.1f},{p.at.isoformat()},{_dollars(p.min_microusd)},"
        f"{_dollars(p.p10_microusd)},{_dollars(p.median_microusd)}"
        for p in points
    )
    last = points[-1]
    return (
        f'<svg class="chart" viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{escape(title)}" '
        f'data-points="{escape(data)}" data-top="{PAD_TOP}" data-bottom="{HEIGHT - PAD_BOTTOM}">'
        f"<title>{escape(title)}</title>"
        + "".join(grid)
        + "".join(days)
        + f'<polygon class="chart__band" points="{band_top} {band_bottom}"/>'
        + f'<polyline class="chart__line" points="{line}"/>'
        + f'<circle class="chart__end" cx="{x(last.at.timestamp()):.1f}" cy="{y(last.min_microusd):.1f}" r="4"/>'
        + f'<line class="chart__crosshair" x1="0" x2="0" y1="{PAD_TOP}" y2="{HEIGHT - PAD_BOTTOM}" hidden/>'
        + "</svg>"
    )


# Machine use (a job's page): small line charts of one figure over a fixed window, so the charts line up.
METRIC_WIDTH, METRIC_HEIGHT = 720, 150
METRIC_PAD_LEFT, METRIC_PAD_RIGHT, METRIC_PAD_TOP, METRIC_PAD_BOTTOM = 56, 16, 10, 24
#: Points further apart than this are drawn as separate lines: the machine was stopped, or its minutes never came.
METRIC_GAP_SECONDS = 5 * 60


def metric_chart_svg(
    points: list[tuple[datetime, float, float | None]],
    *,
    title: str,
    start: datetime,
    end: datetime,
    y_max: float,
    unit: str,
    limit: float | None = None,
    part: list[float] | None = None,
    gap_seconds: float = METRIC_GAP_SECONDS,
) -> str:
    """One figure over [start, end]: each minute's mean as a line, with a band up to its peak (the third value, when
    known), both broken where points are more than `gap_seconds` apart, and an optional dashed `limit` (a memory limit,
    say). `part`, one value per point, fills the share of each mean that one source had (the network the runner's own
    saves used) from zero up. Ticks are 0, half and `y_max`, labelled with `unit`. Empty string with no points."""
    if not points or y_max <= 0:
        return ""
    t0, t1 = start.timestamp(), max(end.timestamp(), start.timestamp() + 1)
    plot_w = METRIC_WIDTH - METRIC_PAD_LEFT - METRIC_PAD_RIGHT
    plot_h = METRIC_HEIGHT - METRIC_PAD_TOP - METRIC_PAD_BOTTOM

    def x(t: float) -> float:
        return METRIC_PAD_LEFT + (t - t0) / (t1 - t0) * plot_w

    def y(v: float) -> float:
        return METRIC_PAD_TOP + (1 - min(max(v, 0), y_max) / y_max) * plot_h

    def label(v: float) -> str:
        return f"{v:.0f}{unit}" if v >= 10 or v == 0 else f"{v:.1f}{unit}"

    grid = []
    for v in (0, y_max / 2, y_max):
        gy = y(v)
        grid.append(
            f'<line class="chart__grid" x1="{METRIC_PAD_LEFT}" x2="{METRIC_WIDTH - METRIC_PAD_RIGHT}" '
            f'y1="{gy:.1f}" y2="{gy:.1f}"/>'
            f'<text class="chart__tick" x="{METRIC_PAD_LEFT - 6}" y="{gy + 4:.1f}" text-anchor="end">'
            f"{escape(label(v))}</text>"
        )
    hours = max(1, round((t1 - t0) / 3600 / 6))  # about six time labels
    ticks = []
    tick = start.replace(minute=0, second=0, microsecond=0)
    while tick.timestamp() <= t1:
        if tick.timestamp() >= t0 and tick.hour % hours == 0:
            ticks.append(
                f'<text class="chart__tick" x="{x(tick.timestamp()):.1f}" y="{METRIC_HEIGHT - 6}" '
                f'text-anchor="middle" data-local="tick" data-at="{tick.isoformat()}">{tick:%H:%M}</text>'
            )
        tick += timedelta(hours=1)
    segments: list[list[tuple[float, float, float, float]]] = []
    previous = None
    for i, (at, mean, peak) in enumerate(points):
        t = at.timestamp()
        if previous is None or t - previous > gap_seconds:
            segments.append([])
        share = min(part[i], mean) if part is not None and i < len(part) else 0.0
        segments[-1].append((x(t), y(mean), y(max(peak, mean)) if peak is not None else y(mean), y(share)))
        previous = t
    drawn = []
    floor = y(0)
    for segment in segments:
        if len(segment) == 1:
            px, py, _, _ = segment[0]
            drawn.append(f'<circle class="chart__end" cx="{px:.1f}" cy="{py:.1f}" r="2.5"/>')
            continue
        top = " ".join(f"{px:.1f},{peak_y:.1f}" for px, _, peak_y, _ in segment)
        bottom = " ".join(f"{px:.1f},{py:.1f}" for px, py, _, _ in reversed(segment))
        drawn.append(f'<polygon class="chart__band" points="{top} {bottom}"/>')
        if part is not None and any(part_y < floor for *_, part_y in segment):
            area = " ".join(f"{px:.1f},{part_y:.1f}" for px, _, _, part_y in segment)
            edges = f"{segment[-1][0]:.1f},{floor:.1f} {segment[0][0]:.1f},{floor:.1f}"
            drawn.append(f'<polygon class="chart__part" points="{area} {edges}"/>')
        line = " ".join(f"{px:.1f},{py:.1f}" for px, py, _, _ in segment)
        drawn.append(f'<polyline class="chart__line" points="{line}"/>')
    limit_line = ""
    if limit is not None and 0 < limit <= y_max:
        ly = y(limit)
        limit_line = (
            f'<line class="chart__limit" x1="{METRIC_PAD_LEFT}" x2="{METRIC_WIDTH - METRIC_PAD_RIGHT}" '
            f'y1="{ly:.1f}" y2="{ly:.1f}"/>'
        )
    return (
        f'<svg class="chart chart--metric" viewBox="0 0 {METRIC_WIDTH} {METRIC_HEIGHT}" role="img" '
        f'aria-label="{escape(title)}"><title>{escape(title)}</title>'
        + "".join(grid)
        + "".join(ticks)
        + limit_line
        + "".join(drawn)
        + "</svg>"
    )


# Totals over time (the admins' statistics): one bar for each day or month. Small, so that several sit side by side on
# the same days; `static/js/bar-chart.js` adds the hover layer.
BAR_WIDTH, BAR_HEIGHT = 480, 190
BAR_PAD_LEFT, BAR_PAD_RIGHT, BAR_PAD_TOP, BAR_PAD_BOTTOM = 52, 8, 12, 26
BAR_MAX_WIDTH = 24


def _round_step(span: float) -> float:
    """1, 2 or 5 times a power of ten: about four steps to `span`."""
    step = 10.0 ** math.floor(math.log10(span / 4))
    return next((step * n for n in (1, 2, 5) if step * n * 4 >= span), step * 10)


def bar_chart_svg(
    bars: list[tuple[str, str, float, str]], *, title: str, tick: Callable[[float], str], whole: bool = False
) -> str:
    """Bars of one figure, each `(label, short label, value, value as text)`, from zero: a value under it (a
    correction) hangs down. `tick` writes the axis; `whole` keeps its steps at 1 or more. Empty string when every
    value is zero."""
    if not any(value for _, _, value, _ in bars):
        return ""
    high, low = max(0.0, *(b[2] for b in bars)), min(0.0, *(b[2] for b in bars))
    step = _round_step(high - low)
    if whole:
        step = max(step, 1.0)
    top, bottom = math.ceil(high / step) * step, math.floor(low / step) * step
    plot_w = BAR_WIDTH - BAR_PAD_LEFT - BAR_PAD_RIGHT
    plot_h = BAR_HEIGHT - BAR_PAD_TOP - BAR_PAD_BOTTOM
    slot = plot_w / len(bars)
    width = min(max(slot - 2, slot * 0.6), BAR_MAX_WIDTH)

    def y(value: float) -> float:
        return BAR_PAD_TOP + (top - value) / (top - bottom) * plot_h

    drawn = []
    for n in range(round((top - bottom) / step) + 1):
        value = bottom + n * step
        drawn.append(
            f'<line class="chart__grid" x1="{BAR_PAD_LEFT}" x2="{BAR_WIDTH - BAR_PAD_RIGHT}" '
            f'y1="{y(value):.1f}" y2="{y(value):.1f}"/>'
            f'<text class="chart__tick" x="{BAR_PAD_LEFT - 6}" y="{y(value) + 4:.1f}" text-anchor="end">'
            f"{escape(tick(value))}</text>"
        )
    every = math.ceil(len(bars) / 5)  # about five labels, which fit a phone too
    for n, (label, short, value, text) in enumerate(bars):
        middle = BAR_PAD_LEFT + slot * (n + 0.5)
        if n % every == 0:
            drawn.append(
                f'<text class="chart__tick" x="{middle:.1f}" y="{BAR_HEIGHT - 6}" text-anchor="middle">'
                f"{escape(short)}</text>"
            )
        shape = ""
        if value:
            # Rounded at the end of the value, square at zero.
            x, end, zero = middle - width / 2, y(value), y(0)
            radius = min(3.0, width / 2, abs(zero - end))
            curve = radius if value > 0 else -radius
            shape = (
                f'<path class="chart__bar" d="M{x:.1f} {zero:.1f}V{end + curve:.1f}'
                f"Q{x:.1f} {end:.1f} {x + radius:.1f} {end:.1f}H{x + width - radius:.1f}"
                f'Q{x + width:.1f} {end:.1f} {x + width:.1f} {end + curve:.1f}V{zero:.1f}Z"/>'
            )
        drawn.append(
            f'<g class="chart__slot" data-label="{escape(label)}" data-value="{escape(text)}" data-x="{middle:.1f}">'
            f'<rect class="chart__hit" x="{BAR_PAD_LEFT + slot * n:.1f}" y="{BAR_PAD_TOP}" '
            f'width="{slot:.1f}" height="{plot_h}"/>{shape}</g>'
        )
    return (
        f'<svg class="chart chart--bars" viewBox="0 0 {BAR_WIDTH} {BAR_HEIGHT}" role="img" '
        f'aria-label="{escape(title)}">' + "".join(drawn) + "</svg>"
    )
