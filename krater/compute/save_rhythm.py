"""How often a running job's checkpoints have been reaching storage: its own rhythm, learned from what its runner
reported of its uploads each minute (`ComputeMetric.sync["checkpoints"]`).

A program saves on its own clock, which can be slower than the runner's upload interval: one that writes a checkpoint
every 20 minutes, uploaded every 10, stores one every 20 to 30 minutes, and a warning after twice the upload interval
(`compute_files.OVERDUE_INTERVALS`) would come between every two of them. So the warning (`checkpoint_watch`), the
job page and a move's warning give a job its usual gap between saves on top of that.

A save is one burst of upload minutes (minutes at most `BURST_MINUTES` apart). A small one beside the big ones, under
`SMALL_SHARE` of the largest, is no save: a 3 KB state file isn't what a move goes on from. The gap is the longest of
the last `RECENT_GAPS` gaps between saves, so one slow save doesn't widen it for good; with one save so far, how long
the command ran before it. At most `MAX_GAP_MINUTES`. Counted from the command's start (`preparing.command_since`),
so an earlier attempt's or machine's saves don't count.

The figures are the runner's claims, like all metrics (`ComputeMetric`): they only make a warning come later.
Framework-free.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import preparing
from krater.models import ComputeJob, ComputeMetric
from krater.services import compute_files, compute_jobs

#: Upload minutes at most this far apart are one save.
BURST_MINUTES = 2
#: A burst under this share of the largest one is no save.
SMALL_SHARE = 0.01
#: The gap is the longest of this many last gaps between saves.
RECENT_GAPS = 3
#: A learned gap never waits longer than this.
MAX_GAP_MINUTES = 6 * 60


def _bytes(sync: dict | None) -> int:
    area = (sync or {}).get("checkpoints")
    try:
        return int(area.get("out_bytes") or 0) if isinstance(area, dict) else 0
    except (TypeError, ValueError):
        return 0


def gap_minutes(uploads: list[tuple[datetime, int]], *, since: datetime | None) -> float | None:
    """The job's usual gap between saves in minutes, from its upload minutes `(when, bytes)`, or None when it hasn't
    saved yet. `since`: when its command started."""
    bursts: list[list] = []  # [last minute, bytes]
    for when, size in sorted(u for u in uploads if u[1] > 0):
        if bursts and when - bursts[-1][0] <= timedelta(minutes=BURST_MINUTES):
            bursts[-1][0] = when
            bursts[-1][1] += size
        else:
            bursts.append([when, size])
    if not bursts:
        return None
    largest = max(size for _, size in bursts)
    saves = [when for when, size in bursts if size >= SMALL_SHARE * largest]
    if len(saves) >= 2:
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(saves, saves[1:], strict=False)]
        gap = max(gaps[-RECENT_GAPS:])
    elif since is not None and saves[0] > since:
        gap = (saves[0] - since).total_seconds() / 60
    else:
        return None
    return min(gap, MAX_GAP_MINUTES)


def job_gap_minutes(session: Session, job: ComputeJob, *, since: datetime | None) -> float | None:
    """`gap_minutes` for a job, from its runner's records since its command started (None before that)."""
    if since is None:
        return None
    rows = session.execute(
        sa.select(ComputeMetric.sampled_at, ComputeMetric.sync).where(
            ComputeMetric.job_id == job.id,
            ComputeMetric.sampled_at >= since,
            ComputeMetric.sync.has_key("checkpoints"),
        )
    ).all()
    return gap_minutes([(when, _bytes(sync)) for when, sync in rows], since=since)


def freshness(
    session: Session,
    job: ComputeJob,
    files: list[compute_files.JobFile],
    *,
    now: datetime,
    running_since: datetime | None = None,
) -> dict:
    """`compute_files.checkpoint_freshness` with the job's upload interval and its own gap between saves.
    `running_since`: when its command started, if the caller knows better than `preparing.command_since`."""
    since = running_since if running_since is not None else preparing.command_since(job)
    return compute_files.checkpoint_freshness(
        files,
        every_minutes=job.checkpoint_upload_minutes or compute_jobs.DEFAULT_CHECKPOINT_UPLOAD_MINUTES,
        running_since=since,
        now=now,
        gap_minutes=job_gap_minutes(session, job, since=preparing.command_since(job) or since),
    )
