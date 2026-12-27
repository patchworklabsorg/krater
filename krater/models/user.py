"""User: Krater's handle on a Weave account, keyed by `weave_sub` (the Patchwork ID).

Weave stores member data. Krater keeps no name or email here: it reads them from Weave when it needs
them (`krater.services.people`). Roles live in Weave too; `roles_cached` is for display only (see
CLAUDE.md and docs/weave-integration.md)."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from krater.db import Base
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    weave_sub: Mapped[str] = mapped_column(sa.String(64), unique=True, nullable=False)
    # Weave's `slack_id`, as of the latest sign-in or directory lookup. Only maps a Slack click to a Krater user;
    # the click is then re-checked against Weave by `weave_sub`. Unique so a click maps to one user.
    slack_user_id: Mapped[str | None] = mapped_column(sa.String(64), unique=True, nullable=True)
    # Krater role names (`ganymede:*`) Weave last reported, at sign-in or a directory lookup. Display and
    # navigation only: every action re-checks Weave (see `krater.web.deps.fresh_actor`).
    roles_cached: Mapped[list[str]] = mapped_column(ARRAY(sa.String), nullable=False, default=list, server_default="{}")
    last_login_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<User {self.weave_sub}>"
