"""What an event from Stash makes Krater do: read the archive or the follow it names again, soon.

An event is a hint, never a fact. `record` keeps its id, so the same event twice counts once, and the ids it names. The
worker's next run (`krater.stash.sender.deliver`) calls `mark`, which sets `refresh_due_at` on the rows with those ids,
and then reads them with the same code as the poll, whatever the event said. So an event that is late, out of order or
lost does no harm. See `docs/stash-integration.md` "Events from Stash".
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.models import StashArchive, StashEvent, StashFollow, StashLastArchive, StashOutputArchive

logger = logging.getLogger(__name__)

#: The events Krater acts on. All of them mean the same to it: read the archive and the follow it names again.
EVENT_TYPES = frozenset({"archive.finished", "follow.archived", "follow.history_rewritten", "follow.stopped"})

#: How long a handled event is kept, to drop a repeat. Stash gives up on an event after about a day.
KEEP = timedelta(days=7)

#: How long a row an event made due waits after a read that failed.
RETRY_AFTER = timedelta(minutes=5)

MAX_ID_LENGTH = 64


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= MAX_ID_LENGTH else None


def record(session: Session, event: dict) -> bool:
    """Keep `event` (the body Stash signed) for the worker. Returns whether there is something new to do: `False` for an
    event Krater already has, and for a type it doesn't know. Raises `ValueError` when the body has no usable `id` or
    `type`. The caller commits. It touches no archive or follow row: the worker can hold one while Stash answers, and
    this has to be quick."""
    event_id, event_type, data = _id(event.get("id")), _id(event.get("type")), event.get("data")
    if event_id is None or event_type is None:
        raise ValueError("not an event")
    if event_type not in EVENT_TYPES:
        logger.info("stash: ignored event %s of the unknown type %r", event_id, event_type)
        return False
    if not isinstance(data, dict):
        data = {}
    stmt = (
        insert(StashEvent)
        .values(id=event_id, type=event_type, archive_id=_id(data.get("archive")), follow_id=_id(data.get("follow")))
        .on_conflict_do_nothing(index_elements=[StashEvent.id])
        .returning(StashEvent.id)
    )
    if session.execute(stmt).first() is None:
        logger.info("stash: dropped event %s, which came before", event_id)
        return False
    return True


def mark(session: Session, *, now: datetime) -> None:
    """Set `refresh_due_at` on the rows each waiting event names, and drop old events. Commits after each event, so no
    run holds two events' rows at once."""
    session.execute(sa.delete(StashEvent).where(StashEvent.handled_at < now - KEEP))
    session.commit()
    while True:
        event = session.scalars(
            sa.select(StashEvent)
            .where(StashEvent.handled_at.is_(None))
            .order_by(StashEvent.received_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        ).first()
        if event is None:
            session.commit()
            return
        known = 0
        # More than one row can have an id: two links of one project that Stash takes for the same URL.
        if event.archive_id is not None:
            for table in (StashArchive, StashLastArchive, StashOutputArchive):
                known += session.execute(
                    sa.update(table)
                    .where(table.archive_id == event.archive_id)
                    # `updated_at` stays: it orders the read-back, and this isn't a look at the archive.
                    .values(refresh_due_at=now, updated_at=table.updated_at)
                ).rowcount
        if event.follow_id is not None:
            known += session.execute(
                sa.update(StashFollow)
                .where(StashFollow.follow_id == event.follow_id)
                .values(refresh_due_at=now, updated_at=StashFollow.updated_at)
            ).rowcount
        if not known:
            logger.info(
                "stash: event %s (%s) names nothing Krater knows: archive %s, follow %s",
                event.id,
                event.type,
                event.archive_id,
                event.follow_id,
            )
        event.handled_at = now
        session.commit()


def settle(
    row: StashArchive | StashLastArchive | StashOutputArchive | StashFollow,
    due: datetime | None,
    *,
    now: datetime,
    read: bool,
) -> None:
    """After a read of `row`, which was due at `due`: nothing more waits when Stash answered (`read`), else try again
    after `RETRY_AFTER`. An event that came during the read has moved the time, and gets a read of its own."""
    if row.refresh_due_at == due and due is not None:
        row.refresh_due_at = None if read else now + RETRY_AFTER


__all__ = ["EVENT_TYPES", "KEEP", "RETRY_AFTER", "mark", "record", "settle"]
