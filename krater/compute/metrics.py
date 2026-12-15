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
_BOOT = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_BYTES = 1 << 50  # a petabyte: more than any machine Krater rents


def _number(value: Any, low: float, high: float) -> float | None:
    """A finite number in [low, high], or None. Booleans are not numbers."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    if not math.isfinite(value) or value < low or value > high:
        return None
    return value


def _whole(value: Any, high: int = _MAX_BYTES) -> int | None:
    number = _number(value, 0, high)
    return None if number is None else int(number)


def _gpus(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    gpus: dict[int, dict[str, Any]] = {}
    for entry in raw[:MAX_GPUS]:
        if not isinstance(entry, dict):
            continue
        index = _whole(entry.get("index"), 63)
        if index is None or index in gpus:
            continue
        gpu: dict[str, Any] = {"index": index}
        figures = {
            "util": _number(entry.get("util"), 0, 100),
            "mem_bytes": _whole(entry.get("mem_bytes")),
            "mem_peak_bytes": _whole(entry.get("mem_peak_bytes")),
            "mem_total_bytes": _whole(entry.get("mem_total_bytes")),
            "temp_c": _number(entry.get("temp_c"), -50, 150),
            "power_w": _number(entry.get("power_w"), 0, 5000),
            "power_limit_w": _number(entry.get("power_limit_w"), 0, 5000),
        }
        gpu.update({key: value for key, value in figures.items() if value is not None})
        gpus[index] = gpu
    return [gpus[i] for i in sorted(gpus)]


def _row(instance: ComputeInstance, boot: str, raw: Any, *, now: datetime) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    seq = _whole(raw.get("seq"), 1 << 62)
    age = _number(raw.get("age_seconds"), 0, MAX_AGE.total_seconds())
    if not seq or age is None:
        return None
    sampled_at = now - timedelta(seconds=age)
    # Not before the machine was rented: nothing ran on it then.
    if instance.created_at is not None and sampled_at < instance.created_at - timedelta(minutes=2):
        return None
    cpu_limit = _number(raw.get("cpu_limit"), 0, 1024)
    cpu_cores = _number(raw.get("cpu_cores"), 0, cpu_limit * CPU_OVERSHOOT if cpu_limit else 1024)
    if cpu_cores is not None and cpu_limit:
        # A maxed-out container reads a little over its limit (the runner's own reads are throttled with it).
        cpu_cores = min(cpu_cores, cpu_limit)
    return {
        "job_id": instance.job_id,
        "instance_id": instance.id,
        "boot": boot,
        "seq": seq,
        "sampled_at": sampled_at,
        "seconds": _number(raw.get("seconds"), 0, 3600) or 0.0,
        "cpu_cores": cpu_cores,
        "cpu_limit": cpu_limit,
        "mem_bytes": _whole(raw.get("mem_bytes")),
        "mem_peak_bytes": _whole(raw.get("mem_peak_bytes")),
        "mem_limit_bytes": _whole(raw.get("mem_limit_bytes")),
        "oom_kills": _whole(raw.get("oom_kills"), 1 << 40),
        "disk_used_bytes": _whole(raw.get("disk_used_bytes")),
        "disk_total_bytes": _whole(raw.get("disk_total_bytes")),
        "net_in_bytes": _whole(raw.get("net_in_bytes")),
        "net_out_bytes": _whole(raw.get("net_out_bytes")),
        "gpus": _gpus(raw.get("gpus")),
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
    """The newest minute, for a job page's "now" figures. Percentages are of what the container may use."""

    at: datetime
    cpu_cores: float | None
    cpu_limit: float | None
    cpu_percent: float | None
    mem_bytes: int | None
    mem_limit_bytes: int | None
    oom_kills: int | None
    disk_used_bytes: int | None
    disk_total_bytes: int | None
    gpus: list[dict[str, Any]]


def latest(rows: list[ComputeMetric]) -> Now | None:
    if not rows:
        return None
    row = rows[-1]
    percent = None
    if row.cpu_cores is not None and row.cpu_limit:
        percent = min(100.0, row.cpu_cores / row.cpu_limit * 100)
    return Now(
        at=row.sampled_at,
        cpu_cores=row.cpu_cores,
        cpu_limit=row.cpu_limit,
        cpu_percent=percent,
        mem_bytes=row.mem_peak_bytes if row.mem_peak_bytes is not None else row.mem_bytes,
        mem_limit_bytes=row.mem_limit_bytes,
        oom_kills=row.oom_kills,
        disk_used_bytes=row.disk_used_bytes,
        disk_total_bytes=row.disk_total_bytes,
        gpus=list(row.gpus or []),
    )


CSV_COLUMNS = (
    "sampled_at",
    "instance_id",
    "seconds",
    "cpu_cores",
    "cpu_limit",
    "mem_bytes",
    "mem_peak_bytes",
    "mem_limit_bytes",
    "oom_kills",
    "disk_used_bytes",
    "disk_total_bytes",
    "net_in_bytes",
    "net_out_bytes",
    "gpu_index",
    "gpu_util",
    "gpu_mem_bytes",
    "gpu_mem_peak_bytes",
    "gpu_mem_total_bytes",
    "gpu_temp_c",
    "gpu_power_w",
    "gpu_power_limit_w",
)


def csv_rows(rows: list[ComputeMetric]) -> list[list[Any]]:
    """One line per minute and GPU (one line, with the GPU columns blank, for a minute without GPUs)."""
    out: list[list[Any]] = []
    for row in rows:
        base = [
            row.sampled_at.isoformat(),
            str(row.instance_id),
            round(row.seconds, 1),
            *(
                "" if v is None else (round(v, 3) if isinstance(v, float) else v)
                for v in (
                    row.cpu_cores,
                    row.cpu_limit,
                    row.mem_bytes,
                    row.mem_peak_bytes,
                    row.mem_limit_bytes,
                    row.oom_kills,
                    row.disk_used_bytes,
                    row.disk_total_bytes,
                    row.net_in_bytes,
                    row.net_out_bytes,
                )
            ),
        ]
        keys = ("index", "util", "mem_bytes", "mem_peak_bytes", "mem_total_bytes", "temp_c", "power_w", "power_limit_w")
        for gpu in row.gpus or [{}]:
            out.append(base + [gpu.get(key, "") for key in keys])
    return out
