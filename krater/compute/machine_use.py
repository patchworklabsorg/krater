"""A partner machine's own resource use, as its agent says with a poll (`use`, docs/compute/partner.md): the newest
reading on the machine's row, a history of at most one row per `SAMPLE_EVERY`, and its deletion after
`compute_metrics_retention_days`.

A reading is a claim, checked and bounded like a runner's (`krater.compute.metrics`). One that fails a check loses
that figure, and nothing here ever fails a poll. The agent leaves `use` out while the partner uses the machine and
outside the site's hours, and Krater keeps nothing of that time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute.metrics import MAX_BPS, gpu_figures, number, whole
from krater.models import PartnerMachine, PartnerMachineMetric

#: An older reading is dropped: it says nothing about the machine now.
MAX_AGE = timedelta(minutes=5)
#: A machine's history has at most one row for this long, however often its agent polls.
SAMPLE_EVERY = timedelta(minutes=5)
MAX_CORES = 1024

_PERCENTS = ("cpu_percent", "cpu_peak_percent")
_BYTES = ("mem_bytes", "mem_total_bytes", "disk_used_bytes", "disk_total_bytes")
#: Bytes per second.
_RATES = ("net_in_bps", "net_out_bps", "net_speed_bps")


@dataclass(frozen=True)
class Reading:
    age: timedelta
    #: The figures that passed, by their column's name. `gpus` is always there.
    figures: dict[str, Any]


def parse(raw: Any) -> Reading | None:
    """The poll's `use`, checked. None without a usable age or with no figure at all."""
    if not isinstance(raw, dict):
        return None
    age = number(raw.get("age_seconds"), 0, MAX_AGE.total_seconds())
    if age is None:
        return None
    found = {
        **{key: number(raw.get(key), 0, 100) for key in _PERCENTS},
        **{key: whole(raw.get(key)) for key in _BYTES},
        **{key: number(raw.get(key), 0, MAX_BPS) for key in _RATES},
        "cpu_cores": whole(raw.get("cpu_cores"), MAX_CORES),
    }
    figures = {key: value for key, value in found.items() if value is not None}
    gpus = gpu_figures(raw.get("gpus"))
    if not figures and not gpus:
        return None
    seconds = number(raw.get("seconds"), 0, 3600)
    if seconds is not None:
        figures["seconds"] = seconds
    return Reading(age=timedelta(seconds=age), figures={**figures, "gpus": gpus})


def record(session: Session, machine: PartnerMachine, reading: Reading | None, *, hours: bool, now: datetime) -> None:
    """Keep what a poll said of `machine`, whose row the caller holds (so two polls can't both add a row). While the
    partner uses the machine, or outside the site's `hours`, nothing is kept, and the newest reading goes too."""
    if not (machine.available and hours):
        machine.use, machine.use_at = None, None
        return
    if reading is None:
        return  # the old reading ages out by itself
    at = now - reading.age
    if machine.use_at is None or at >= machine.use_at:
        machine.use, machine.use_at = reading.figures, at
    newest = session.scalar(
        sa.select(sa.func.max(PartnerMachineMetric.sampled_at)).where(PartnerMachineMetric.machine_id == machine.id)
    )
    if newest is None or at - newest >= SAMPLE_EVERY:
        session.add(PartnerMachineMetric(machine_id=machine.id, sampled_at=at, **reading.figures))


def history(session: Session, machine: PartnerMachine, *, since: datetime) -> list[PartnerMachineMetric]:
    """The machine's rows since `since`, oldest first."""
    return list(
        session.scalars(
            sa.select(PartnerMachineMetric)
            .where(PartnerMachineMetric.machine_id == machine.id, PartnerMachineMetric.sampled_at >= since)
            .order_by(PartnerMachineMetric.sampled_at)
        )
    )


def delete_old(session: Session, *, now: datetime, days: int) -> int:
    """Delete rows older than `days`; returns how many."""
    result = session.execute(
        sa.delete(PartnerMachineMetric).where(PartnerMachineMetric.sampled_at < now - timedelta(days=days))
    )
    return result.rowcount or 0
