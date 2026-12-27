"""add partner machine disk

Revision ID: e3b7d5a1c9f4
Revises: c4a8e2d6f1b9
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "e3b7d5a1c9f4"
down_revision = "c4a8e2d6f1b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("partner_machines", sa.Column("disk", postgresql.JSONB(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("partner_machines", "disk")
