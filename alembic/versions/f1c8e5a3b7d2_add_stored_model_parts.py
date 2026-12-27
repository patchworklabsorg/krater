"""add stored model parts

Revision ID: f1c8e5a3b7d2
Revises: d2f7a4c8e6b1
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "f1c8e5a3b7d2"
down_revision = "d2f7a4c8e6b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stored_model_parts",
        sa.Column("model_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column("number", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("blocks", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["model_id"], ["stored_models.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("model_id", "file_id", "number"),
    )


def downgrade() -> None:
    op.drop_table("stored_model_parts")
