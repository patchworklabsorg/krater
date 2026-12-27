"""add when a model is expected

Revision ID: a7d4b9e2c6f1
Revises: f1c8e5a3b7d2
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "a7d4b9e2c6f1"
down_revision = "f1c8e5a3b7d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stored_models", sa.Column("expected_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("stored_models", "expected_at")
