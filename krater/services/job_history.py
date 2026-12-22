"""Deleting the record of finished background jobs. procrastinate keeps every job and its events for ever, and Krater's
periodic tasks alone make about 17,000 jobs a day; the admin alerts read those tables every few minutes."""

from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

KEEP_SUCCEEDED = timedelta(days=7)
#: Longer, for whoever looks into a failure. The admin alert itself reads only the last hour.
KEEP_OTHERS = timedelta(days=30)
#: One transaction's worth: the first run meets months of jobs, and the worker's own queries wait on none of it.
BATCH = 5_000

_DELETE = sa.text(
    "DELETE FROM procrastinate_jobs WHERE id IN ("
    "SELECT j.id FROM procrastinate_jobs j "
    "WHERE j.status::text = ANY(:statuses) "
    "AND NOT EXISTS (SELECT 1 FROM procrastinate_events e WHERE e.job_id = j.id AND e.at >= :cutoff) "
    "ORDER BY j.id LIMIT :batch)"
)


def delete_old(session: Session, *, now: datetime) -> int:
    """Delete one batch of jobs (and, by cascade, their events) that finished long enough ago; how many went. Never a
    job that waits or runs. The caller commits, and calls again until it returns 0."""
    deleted = 0
    for statuses, keep in (
        (["succeeded"], KEEP_SUCCEEDED),
        (["failed", "cancelled", "aborted"], KEEP_OTHERS),
    ):
        result = session.execute(_DELETE, {"statuses": statuses, "cutoff": now - keep, "batch": BATCH})
        deleted += result.rowcount
    return deleted
