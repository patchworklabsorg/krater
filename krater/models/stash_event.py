"""StashEvent: one event Stash sent Krater (`POST /stash/events`): "this archive, or this follow, changed".

The row drops an event that arrives twice, and tells the worker what to read. It holds ids only: what changed, Krater
reads back from Stash (`krater.services.stash_events`). See `docs/stash-integration.md` "Events from Stash".
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base


class StashEvent(Base):
    __tablename__ = "stash_events"

    #: Stash's id of the event (`evt_...`), the same on each try.
    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    archive_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    follow_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    #: When the worker marked the event's rows to be read back. Null: not yet.
    handled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
