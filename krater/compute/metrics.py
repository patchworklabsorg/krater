"""A rented machine's resource use: the minutes its runner reports (`POST /runner/v1/metrics`, runner/metrics.go),
what a job's page shows of them, and their deletion after `compute_metrics_retention_days`.

A record is a claim. The runner runs the member's code as root and holds the token, so every figure is checked and
bounded here, a machine may store only so many rows a day, and nothing in Krater bills, caps or stops on them. A
record that fails a check loses that figure (or, without a usable seq or age, is skipped); a well-formed batch is
always answered 2xx, because the runner keeps resending a batch until it is.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.models import ComputeInstance, ComputeJob, ComputeMetric
from krater.services.errors import ValidationFailed

#: The most records one request may carry (the runner sends up to 120).
MAX_RECORDS_PER_REQUEST = 200
#: The oldest a record may be when it arrives: the runner keeps a day of them; a little slack for the trip.
MAX_AGE = timedelta(hours=26)
#: The most rows one machine may store per MAX_AGE window: two a minute, so a backlog and a restart both fit.
MAX_ROWS_PER_WINDOW = 2 * 26 * 60
MAX_GPUS = 16
#: How far over its CPU limit a minute may read before the figure is dropped as untrue (more is clamped to the limit).
CPU_OVERSHOOT = 1.5
#: The GPU makers a runner reads (runner/gpus.go).
GPU_VENDORS = ("amd", "intel", "nvidia")
#: The fastest network a record may claim, bytes per second (800 Gbit/s).
MAX_BPS = 1e11
#: The storage areas a runner restores and saves (runner/transfers.go), in the order a page lists them.
SYNC_AREAS = ("checkpoints", "workspace", "outputs", "inputs", "logs")
_SYNC_FIGURES = ("in_bytes", "out_bytes", "in_bps", "in_peak_bps", "out_bps", "out_peak_bps")
_BOOT = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_BYTES = 1 << 50  # a petabyte: more than any machine Krater rents


def number(value: Any, low: float, high: float) -> float | None:
    """A finite number in [low, high], or None. Booleans are not numbers."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        value = float(value)
    except OverflowError:  # JSON can carry a whole number that no float holds
        return None
    if not math.isfinite(value) or value < low or value > high:
        return None
    return value


def whole(value: Any, high: int = _MAX_BYTES) -> int | None:
    found = number(value, 0, high)
    return None if found is None else int(found)


def _name(value: Any) -> str:
    """A GPU's name in plain printable text. Postgres stores no NUL and no half of a surrogate pair: with one of them
    kept, the batch would fail, and the runner would send it again for good."""
    return "".join(char for char in value if char.isprintable()).strip()[:80] if isinstance(value, str) else ""


def gpu_figures(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    gpus: dict[tuple[str, int], dict[str, Any]] = {}
    for entry in raw[:MAX_GPUS]:
        if not isinstance(entry, dict):
            continue
        index = whole(entry.get("index"), 63)
        vendor = entry.get("vendor", "nvidia")  # the first runners named no vendor, and read only nvidia-smi
        if index is None or vendor not in GPU_VENDORS or (vendor, index) in gpus:
            continue
        gpu: dict[str, Any] = {"vendor": vendor, "index": index}
        name = _name(entry.get("name"))
        if name:
            gpu["name"] = name
        figures = {
            "util": number(entry.get("util"), 0, 100),
            "util_peak": number(entry.get("util_peak"), 0, 100),
            "mem_bytes": whole(entry.get("mem_bytes")),
            "mem_peak_bytes": whole(entry.get("mem_peak_bytes")),
            "mem_total_bytes": whole(entry.get("mem_total_bytes")),
            "temp_c": number(entry.get("temp_c"), -50, 150),
            "temp_peak_c": number(entry.get("temp_peak_c"), -50, 150),
            "power_w": number(entry.get("power_w"), 0, 5000),
            "power_peak_w": number(entry.get("power_peak_w"), 0, 5000),
            "power_limit_w": number(entry.get("power_limit_w"), 0, 5000),
        }
        gpu.update({key: value for key, value in figures.items() if value is not None})
        gpus[(vendor, index)] = gpu
    return [gpus[key] for key in sorted(gpus)]


def _sync(raw: Any, seconds: float) -> dict[str, dict[str, float | int]]:
    """The runner's own transfers by area. No area can have moved more in its minute than the fastest network could."""
    if not isinstance(raw, dict):
        return {}
    most = int(MAX_BPS * max(seconds, 60))
    sync: dict[str, dict[str, float | int]] = {}
    for area in SYNC_AREAS:
        entry = raw.get(area)
        if not isinstance(entry, dict):
            continue
        figures = {
            "in_bytes": whole(entry.get("in_bytes"), most),
            "out_bytes": whole(entry.get("out_bytes"), most),
            **{key: number(entry.get(key), 0, MAX_BPS) for key in _SYNC_FIGURES[2:]},
        }
        kept = {key: value for key, value in figures.items() if value is not None}
        if kept.get("in_bytes") or kept.get("out_bytes"):
            sync[area] = kept
    return sync


def _cores(value: Any, limit: float | None) -> float | None:
    """Cores busy: up to CPU_OVERSHOOT times the limit counts as the limit (a maxed-out container reads a little
    over it, since the runner's own reads are throttled with it); more is dropped as untrue."""
    cores = number(value, 0, limit * CPU_OVERSHOOT if limit else 1024)
    return min(cores, limit) if cores is not None and limit else cores


def _row(instance: ComputeInstance, boot: str, raw: Any, *, now: datetime) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    seq = whole(raw.get("seq"), 1 << 62)
    age = number(raw.get("age_seconds"), 0, MAX_AGE.total_seconds())
    if not seq or age is None:
        return None
    sampled_at = now - timedelta(seconds=age)
    # Not before the machine was rented: nothing ran on it then.
    if instance.created_at is not None and sampled_at < instance.created_at - timedelta(minutes=2):
        return None
    seconds = number(raw.get("seconds"), 0, 3600) or 0.0
    cpu_limit = number(raw.get("cpu_limit"), 0, 1024)
    return {
        "job_id": instance.job_id,
        "instance_id": instance.id,
        "boot": boot,
        "seq": seq,
        "sampled_at": sampled_at,
        "seconds": seconds,
        "cpu_cores": _cores(raw.get("cpu_cores"), cpu_limit),
        "cpu_peak_cores": _cores(raw.get("cpu_peak_cores"), cpu_limit),
        "cpu_limit": cpu_limit,
        "cpu_throttled_seconds": number(raw.get("cpu_throttled_seconds"), 0, max(seconds, 60) * 1024),
        "mem_bytes": whole(raw.get("mem_bytes")),
        "mem_peak_bytes": whole(raw.get("mem_peak_bytes")),
        "mem_limit_bytes": whole(raw.get("mem_limit_bytes")),
        "oom_kills": whole(raw.get("oom_kills"), 1 << 40),
        "disk_used_bytes": whole(raw.get("disk_used_bytes")),
        "disk_peak_bytes": whole(raw.get("disk_peak_bytes")),
        "disk_total_bytes": whole(raw.get("disk_total_bytes")),
        "net_in_bytes": whole(raw.get("net_in_bytes")),
        "net_out_bytes": whole(raw.get("net_out_bytes")),
        "net_in_bps": number(raw.get("net_in_bps"), 0, MAX_BPS),
        "net_in_peak_bps": number(raw.get("net_in_peak_bps"), 0, MAX_BPS),
        "net_out_bps": number(raw.get("net_out_bps"), 0, MAX_BPS),
        "net_out_peak_bps": number(raw.get("net_out_peak_bps"), 0, MAX_BPS),
        "gpus": gpu_figures(raw.get("gpus")),
        "sync": _sync(raw.get("sync"), seconds),
    }


def record(session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime) -> int:
    """Store the minutes a runner reported, once each; returns how many rows were new. Raises `ValidationFailed` for
    a malformed batch (no boot, no list of records), never for a bad record inside a good one."""
    boot = payload.get("boot")
    records = payload.get("records")
    if not isinstance(boot, str) or not _BOOT.match(boot) or not isinstance(records, list):
        raise ValidationFailed({"records": "A batch of metrics needs a boot and a list of records."})
    rows = [row for raw in records[:MAX_RECORDS_PER_REQUEST] if (row := _row(instance, boot, raw, now=now))]
    if not rows:
        return 0
    stored = session.scalar(
        sa.select(sa.func.count())
        .select_from(ComputeMetric)
        .where(ComputeMetric.instance_id == instance.id, ComputeMetric.sampled_at >= now - MAX_AGE)
    )
    room = MAX_ROWS_PER_WINDOW - (stored or 0)
    if room <= 0:
        return 0
    rows = rows[:room]
    result = session.execute(
        insert(ComputeMetric)
        .values(rows)
        .on_conflict_do_nothing(constraint="uq_compute_metrics_instance_boot_seq")
        .returning(ComputeMetric.id)
    )
    return len(result.all())


def delete_old(session: Session, *, now: datetime, days: int) -> int:
    """Delete rows older than `days`; returns how many."""
    result = session.execute(sa.delete(ComputeMetric).where(ComputeMetric.sampled_at < now - timedelta(days=days)))
    return result.rowcount or 0


def for_job(session: Session, job: ComputeJob, *, since: datetime | None = None) -> list[ComputeMetric]:
    """A job's rows, oldest first, from all its machines; since `since` when given."""
    stmt = sa.select(ComputeMetric).where(ComputeMetric.job_id == job.id)
    if since is not None:
        stmt = stmt.where(ComputeMetric.sampled_at >= since)
    return list(session.scalars(stmt.order_by(ComputeMetric.sampled_at, ComputeMetric.seq)))


@dataclass(frozen=True)
class Now:
    """The newest minute, for a job page's "now" figures: each a mean and a peak. Percentages are of what the
    container may use."""

    at: datetime
    cpu_cores: float | None
    cpu_peak_cores: float | None
    cpu_limit: float | None
    cpu_percent: float | None
    cpu_peak_percent: float | None
    cpu_throttled_seconds: float | None
    mem_bytes: int | None
    mem_peak_bytes: int | None
    mem_limit_bytes: int | None
    oom_kills: int | None
    disk_used_bytes: int | None
    disk_peak_bytes: int | None
    disk_total_bytes: int | None
    net_in_bps: float | None
    net_out_bps: float | None
    net_bps: float | None
    net_peak_bps: float | None
    gpus: list[dict[str, Any]]
    #: The runner's own restores and saves, summed over the rows given: bytes by area (biggest first), all areas
    #: together, and that total's share of the network's bytes in the same minutes (None without network figures).
    sync_bytes: list[tuple[str, int]]
    sync_total_bytes: int
    sync_share: float | None


def _percent(cores: float | None, limit: float | None) -> float | None:
    return min(100.0, cores / limit * 100) if cores is not None and limit else None


def _sum(*values: float | None) -> float | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def network_bps(row: ComputeMetric) -> tuple[float | None, float | None]:
    """Bytes per second received and sent together: the minute's mean, and at most its peak (the two directions'
    peaks added, which may have come at different moments)."""
    return _sum(row.net_in_bps, row.net_out_bps), _sum(row.net_in_peak_bps, row.net_out_peak_bps)


def sync_bps(row: ComputeMetric) -> float:
    """Bytes per second the runner itself moved in the minute, all areas and both directions together."""
    return sum(area.get("in_bps", 0) + area.get("out_bps", 0) for area in (row.sync or {}).values())


def _sync_totals(rows: list[ComputeMetric]) -> tuple[list[tuple[str, int]], int, float | None]:
    by_area = dict.fromkeys(SYNC_AREAS, 0)
    network = 0.0
    counted = False
    for row in rows:
        for area, figures in (row.sync or {}).items():
            if area in by_area:
                by_area[area] += figures.get("in_bytes", 0) + figures.get("out_bytes", 0)
        mean, _ = network_bps(row)
        if mean is not None:
            network += mean * row.seconds
            counted = True
    total = sum(by_area.values())
    areas = sorted(((area, n) for area, n in by_area.items() if n), key=lambda item: -item[1])
    # The runner counts bodies only, the network counter headers and TLS too: a share can't pass 100% but can lag it.
    share = min(1.0, total / network) if counted and network > 0 else None
    return areas, total, share


def latest(rows: list[ComputeMetric]) -> Now | None:
    """The newest minute's figures, and the runner's own transfers summed over all of `rows`."""
    if not rows:
        return None
    row = rows[-1]
    net, net_peak = network_bps(row)
    sync_areas, sync_total, sync_share = _sync_totals(rows)
    return Now(
        at=row.sampled_at,
        cpu_cores=row.cpu_cores,
        cpu_peak_cores=row.cpu_peak_cores,
        cpu_limit=row.cpu_limit,
        cpu_percent=_percent(row.cpu_cores, row.cpu_limit),
        cpu_peak_percent=_percent(row.cpu_peak_cores, row.cpu_limit),
        cpu_throttled_seconds=row.cpu_throttled_seconds,
        mem_bytes=row.mem_bytes,
        mem_peak_bytes=row.mem_peak_bytes,
        mem_limit_bytes=row.mem_limit_bytes,
        oom_kills=row.oom_kills,
        disk_used_bytes=row.disk_used_bytes,
        disk_peak_bytes=row.disk_peak_bytes,
        disk_total_bytes=row.disk_total_bytes,
        net_in_bps=row.net_in_bps,
        net_out_bps=row.net_out_bps,
        net_bps=net,
        net_peak_bps=net_peak,
        gpus=list(row.gpus or []),
        sync_bytes=sync_areas,
        sync_total_bytes=sync_total,
        sync_share=sync_share,
    )


_MACHINE_COLUMNS = (
    "cpu_cores",
    "cpu_peak_cores",
    "cpu_limit",
    "cpu_throttled_seconds",
    "mem_bytes",
    "mem_peak_bytes",
    "mem_limit_bytes",
    "oom_kills",
    "disk_used_bytes",
    "disk_peak_bytes",
    "disk_total_bytes",
    "net_in_bytes",
    "net_out_bytes",
    "net_in_bps",
    "net_in_peak_bps",
    "net_out_bps",
    "net_out_peak_bps",
)
_GPU_KEYS = (
    "vendor",
    "index",
    "name",
    "util",
    "util_peak",
    "mem_bytes",
    "mem_peak_bytes",
    "mem_total_bytes",
    "temp_c",
    "temp_peak_c",
    "power_w",
    "power_peak_w",
    "power_limit_w",
)
_SYNC_COLUMNS = tuple((area, key) for area in SYNC_AREAS for key in _SYNC_FIGURES)
CSV_COLUMNS = (
    "sampled_at",
    "instance_id",
    "seconds",
    *_MACHINE_COLUMNS,
    *(f"sync_{area}_{key}" for area, key in _SYNC_COLUMNS),
    *(f"gpu_{key}" for key in _GPU_KEYS),
)


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value  # a spreadsheet would run it as a formula, and the job's own code can choose a GPU's name
    return round(value, 3) if isinstance(value, float) else value


def csv_rows(rows: list[ComputeMetric]) -> list[list[Any]]:
    """One line per minute and GPU (one line, with the GPU columns blank, for a minute without GPUs)."""
    out: list[list[Any]] = []
    for row in rows:
        base = [row.sampled_at.isoformat(), str(row.instance_id), round(row.seconds, 1)]
        base += [_cell(getattr(row, column)) for column in _MACHINE_COLUMNS]
        sync = row.sync or {}
        base += [_cell(sync.get(area, {}).get(key)) for area, key in _SYNC_COLUMNS]
        for gpu in row.gpus or [{}]:
            out.append(base + [_cell(gpu.get(key)) for key in _GPU_KEYS])
    return out
