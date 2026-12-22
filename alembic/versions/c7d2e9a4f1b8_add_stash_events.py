"""add stash_events, and refresh_due on the archives and follows Krater asked Stash for

Revision ID: c7d2e9a4f1b8
Revises: b6e2d9f4a1c7
Create Date: 2026-12-22 15:00:00.000000

`stash_events` holds the ids of the events Stash sent, so one that arrives twice counts once. `refresh_due` tells the
worker to read a row back from Stash at its next run. See docs/stash-integration.md "Events from Stash".
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7d2e9a4f1b8"
down_revision: str | Sequence[str] | None = "b6e2d9f4a1c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "stash_events",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("type", sa.String(length=64), nullable=False),
        sa.Column("archive_id", sa.String(length=64), nullable=True),
        sa.Column("follow_id", sa.String(length=64), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stash_events")),
    )
    op.add_column("stash_archives", sa.Column("refresh_due", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("stash_follows", sa.Column("refresh_due", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("stash_follows", "refresh_due")
    op.drop_column("stash_archives", "refresh_due")
    op.drop_table("stash_events")
