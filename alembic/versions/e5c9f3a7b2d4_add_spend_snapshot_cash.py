"""add the cash part of each spend snapshot

Revision ID: e5c9f3a7b2d4
Revises: d4b8e2f6a9c3
Create Date: 2026-11-27 03:00:00.000000

`spend_snapshots.cash_spend_cents` is the part of the spend paid in cash (machines of providers whose funding is
`cash`), which is all Quilt is told. Null means the whole of `estimated_spend_cents`, as for every snapshot so far:
nullable rather than NOT NULL with a default, so the previous release, which doesn't set it, still writes snapshots
that read right.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5c9f3a7b2d4"
down_revision: str | Sequence[str] | None = "d4b8e2f6a9c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("spend_snapshots", sa.Column("cash_spend_cents", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("spend_snapshots", "cash_spend_cents")
