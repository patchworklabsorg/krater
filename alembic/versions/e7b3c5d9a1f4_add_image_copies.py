"""add image_copies, the pull login on compute_instances, and image_imports.no_room

Revision ID: e7b3c5d9a1f4
Revises: 5aa19493e056
Create Date: 2026-12-21 18:00:00.000000

See krater.compute.image_copy, krater.compute.pull_login and krater.compute.image_room. The previous release never
reads any of them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7b3c5d9a1f4"
down_revision: str | Sequence[str] | None = "5aa19493e056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "image_copies",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("source_digest", sa.String(length=80), nullable=False),
        sa.Column("source_image", sa.String(length=500), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("manifests", postgresql.JSONB(), nullable=True),
        sa.Column("blobs", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("no_room", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint("state IN ('pending', 'ready', 'failed')", name=op.f("ck_image_copies_state")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_image_copies_project_id_projects")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_image_copies")),
        sa.UniqueConstraint("project_id", "source_digest", name=op.f("uq_image_copies_project_id")),
    )
    op.add_column("image_imports", sa.Column("no_room", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("compute_jobs", sa.Column("image_copy_id", sa.UUID(), nullable=True))
    op.create_index(op.f("ix_compute_jobs_image_copy_id"), "compute_jobs", ["image_copy_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_compute_jobs_image_copy_id_image_copies"), "compute_jobs", "image_copies", ["image_copy_id"], ["id"]
    )
    op.add_column("compute_instances", sa.Column("pull_token_hash", sa.String(length=64), nullable=True))
    for name in ("pull_expires_at", "pull_served_at", "pull_failed_at", "pulled_at"):
        op.add_column("compute_instances", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.add_column("compute_jobs", sa.Column("held_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("compute_jobs", sa.Column("image_lookup_failures", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    op.drop_column("compute_jobs", "image_lookup_failures")
    op.drop_column("compute_jobs", "held_since")
    for name in ("pulled_at", "pull_failed_at", "pull_served_at", "pull_expires_at"):
        op.drop_column("compute_instances", name)
    op.drop_column("compute_instances", "pull_token_hash")
    op.drop_constraint(op.f("fk_compute_jobs_image_copy_id_image_copies"), "compute_jobs", type_="foreignkey")
    op.drop_index(op.f("ix_compute_jobs_image_copy_id"), table_name="compute_jobs")
    op.drop_column("compute_jobs", "image_copy_id")
    op.drop_column("image_imports", "no_room")
    op.drop_table("image_copies")
