"""add image_scans: what the scanner found in each image of a project

Revision ID: d207d1f9c845
Revises: e7c4b19a3d58
Create Date: 2026-12-22 03:33:38.260677

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d207d1f9c845"
down_revision: str | Sequence[str] | None = "e7c4b19a3d58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "image_scans",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("digest", sa.String(length=80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("layers_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scanner", sa.String(length=200), nullable=True),
        sa.Column("secrets", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("vulnerabilities", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("left_out", sa.Integer(), server_default="0", nullable=False),
        sa.Column("blocked", sa.String(length=16), nullable=True),
        sa.Column("blocked_later_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("allowed", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("allowed_by_id", sa.UUID(), nullable=True),
        sa.Column("allowed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("allowed_reason", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("tried_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gave_up", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("no_room", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("reported", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint("blocked IN ('private_key', 'vulnerability')", name=op.f("ck_image_scans_blocked")),
        sa.ForeignKeyConstraint(["allowed_by_id"], ["users.id"], name=op.f("fk_image_scans_allowed_by_id_users")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_image_scans_project_id_projects")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_image_scans")),
        sa.UniqueConstraint("project_id", "digest", name=op.f("uq_image_scans_project_id")),
    )


def downgrade() -> None:
    op.drop_table("image_scans")
