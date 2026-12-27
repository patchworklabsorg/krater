"""add job moves

Revision ID: c4e8a2d6b9f3
Revises: b8e5c1d7a3f2
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c4e8a2d6b9f3"
down_revision = "b8e5c1d7a3f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid, when = postgresql.UUID(as_uuid=True), sa.DateTime(timezone=True)
    op.create_table(
        "compute_moves",
        sa.Column("id", uuid, primary_key=True),
        sa.Column("job_id", uuid, sa.ForeignKey("compute_jobs.id"), nullable=False),
        sa.Column("from_instance_id", uuid, sa.ForeignKey("compute_instances.id"), nullable=False),
        sa.Column("requested_by_id", uuid, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("requested_at", when, nullable=False),
        sa.Column("by_admin", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("waits", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("chosen_machine", sa.String(128), nullable=True),
        sa.Column("target_machine", sa.String(128), nullable=True),
        sa.Column("held_at", when, nullable=True),
        sa.Column("save_asked_at", when, nullable=True),
        sa.Column("save_told_at", when, nullable=True),
        sa.Column("left_at", when, nullable=True),
        sa.Column("ended_at", when, nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("created_at", when, server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", when, server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "uq_compute_moves_open", "compute_moves", ["job_id"], unique=True, postgresql_where=sa.text("ended_at IS NULL")
    )
    op.create_index("ix_compute_moves_job_id", "compute_moves", ["job_id"])
    op.add_column("partner_assignments", sa.Column("stop_told_at", when, nullable=True))


def downgrade() -> None:
    op.drop_column("partner_assignments", "stop_told_at")
    op.drop_table("compute_moves")
