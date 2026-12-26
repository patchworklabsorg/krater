"""When a job reaches its max runtime or its spend cap, and how it saves its files before that.

A batch job's outputs go to storage only once its command has ended, so a machine that is destroyed at the limit loses
them. Krater says in each heartbeat's answer how long the job has left (`left`), and the runner, which knows what isn't
stored yet and how fast it uploads, stops the command just early enough that the last file is up at the limit
(`runner/limit.go`). It is an estimate: a save that takes longer may go on for `GRACE` past the limit.

A cluster's machines stop together, so Krater ends the cluster (`clusters.settle`), by the longest of their estimates. A
smoke test has a timer of its own (`krater.services.smoke`), and a box is stopped with its disk.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import spend
from krater.models import ComputeInstance, ComputeInstanceState, ComputeJob, ComputeJobKind

#: How far past its limit a job may still save its files.
GRACE = timedelta(minutes=10)
#: The most that a job is stopped ahead of its limit, and the most as a share of its max runtime.
SAVE_MOST = timedelta(minutes=10)
SAVE_SHARE = 4
#: A cluster is ended this much sooner than its files need: its machines hear of it with their next heartbeat.
CLUSTER_MARGIN = timedelta(seconds=45)


@dataclass(frozen=True)
class Left:
    seconds: float  # below 0: past it
    #: "max runtime of 60 minutes", "spend cap of $3.00".
    what: str


def _dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def saves_at_limit(job: ComputeJob) -> bool:
    return job.kind is ComputeJobKind.JOB and not job.smoke_minutes


def save_most(job: ComputeJob) -> timedelta:
    return min(SAVE_MOST, timedelta(minutes=job.max_runtime_minutes) / SAVE_SHARE)


def _since_accrued(row: ComputeInstance, now: datetime) -> float:
    if row.state is not ComputeInstanceState.RUNNING or row.accrued_until is None:
        return 0.0
    return max(0.0, (now - row.accrued_until).total_seconds())


def _spend_left(cap_cents: int, spent_microusd: int, hourly_microusd: int) -> float | None:
    """Until the spend, in whole cents rounded up, is at the cap. None: at this price never."""
    left = (cap_cents - 1) * spend.MICROUSD_PER_CENT - spent_microusd
    if hourly_microusd <= 0:
        return None if left >= 0 else float("-inf")
    return left * spend.SECONDS_PER_HOUR / hourly_microusd


def left(session: Session, rows: Iterable[ComputeInstance], *, now: datetime) -> Left | None:
    """The time until the first limit of the job that `rows` run: one machine, or a cluster's. None without any."""
    rows = list(rows)
    if not rows or not saves_at_limit(rows[0].job):
        return None
    job = rows[0].job
    longest = max(row.run_seconds + _since_accrued(row, now) for row in rows)
    found = [Left(job.max_runtime_minutes * 60 - longest, f"max runtime of {job.max_runtime_minutes} minutes")]
    cap = job.whole.max_spend_cents
    if cap is not None:
        jobs = [each.id for each in job.cluster.members] if job.cluster is not None else [job.id]
        spent = session.scalar(
            sa.select(sa.func.sum(ComputeInstance.accrued_microusd)).where(ComputeInstance.job_id.in_(jobs))
        )
        rates = {row.id: spend.hourly_rate_microusd(row) for row in rows}
        since = sum(rates[row.id] * _since_accrued(row, now) / spend.SECONDS_PER_HOUR for row in rows)
        seconds = _spend_left(cap, int(spent or 0) + round(since), sum(rates.values()))
        if seconds is not None:
            found.append(Left(seconds, f"spend cap of {_dollars(cap)}"))
    return min(found, key=lambda each: each.seconds)


def save_seconds(row: ComputeInstance) -> int | None:
    """How long the machine says that saving its files takes. None: its runner is too old to save them at a limit."""
    said = (row.last_heartbeat or {}).get("save_seconds")
    return said if isinstance(said, int) and not isinstance(said, bool) and said >= 0 else None


def may_still_save(session: Session, row: ComputeInstance, *, now: datetime) -> bool:
    """Past its limit: whether the machine still has time to save its files. The caller knows that it still reports."""
    if save_seconds(row) is None:
        return False
    found = left(session, [row], now=now)
    return found is not None and found.seconds > -GRACE.total_seconds()


def cluster_due(session: Session, rows: list[ComputeInstance], *, now: datetime) -> Left | None:
    """The limit at which a cluster must stop now, for its files to be stored in time. Its machines save by themselves
    once it is over."""
    found = left(session, rows, now=now)
    if found is None:
        return None
    needed = timedelta(seconds=max((save_seconds(row) or 0 for row in rows), default=0))
    lead = min(needed, save_most(rows[0].job)) + min(CLUSTER_MARGIN, save_most(rows[0].job))
    return found if found.seconds <= lead.total_seconds() else None


def wire(session: Session, row: ComputeInstance, *, now: datetime) -> dict[str, Any] | None:
    """What a heartbeat's answer says about the limits: `in` seconds the job is at one of them, `why` is that one, and
    the runner may stop the command `most` seconds ahead. None: the runner has nothing to do."""
    found = left(session, [row], now=now)
    if found is None:
        return None
    most = int(save_most(row.job).total_seconds())
    # A year is as good as never, and any runner can count it.
    return {"in": int(max(-86_400, min(found.seconds, 366 * 86_400))), "why": found.what, "most": most}


def stopped_reason(what: str, *, saved: bool) -> str:
    kept = "Its files were saved first." if saved else "Not all of its files could be saved."
    return f"Stopped at its {what}. {kept}"


__all__ = [
    "CLUSTER_MARGIN",
    "GRACE",
    "SAVE_MOST",
    "Left",
    "cluster_due",
    "left",
    "may_still_save",
    "save_most",
    "save_seconds",
    "saves_at_limit",
    "stopped_reason",
    "wire",
]
