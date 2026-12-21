"""add image_imports and compute_jobs.image_import_id: the SIF built from a job's image

Revision ID: d4a9e2c7f1b3
Revises: c8e1f4a7b2d6
Create Date: 2026-12-21 14:00:00.000000

See krater.compute.image_import and docs/compute/images.md "One image for every provider". The previous release
never reads either; with `KRATER_COMPUTE_IMAGE_IMPORTS` off (the default) nothing writes them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4a9e2c7f1b3"
down_revision: str | Sequence[str] | None = "c8e1f4a7b2d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "image_imports",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_digest", sa.String(length=80), nullable=False),
        sa.Column("source_image", sa.String(length=500), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("needs_sif", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sif_key", sa.String(length=300), nullable=True),
        sa.Column("sif_sha256", sa.String(length=64), nullable=True),
        sa.Column("sif_bytes", sa.BigInteger(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("state IN ('pending', 'ready', 'failed')", name=op.f("ck_image_imports_state")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_image_imports")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_image_imports_project_id_projects")),
        sa.UniqueConstraint("project_id", "source_digest", name=op.f("uq_image_imports_project_id")),
    )
    op.add_column("compute_jobs", sa.Column("image_import_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_index(op.f("ix_compute_jobs_image_import_id"), "compute_jobs", ["image_import_id"])
    op.create_foreign_key(
        op.f("fk_compute_jobs_image_import_id_image_imports"),
        "compute_jobs",
        "image_imports",
        ["image_import_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_compute_jobs_image_import_id_image_imports"), "compute_jobs", type_="foreignkey")
    op.drop_index(op.f("ix_compute_jobs_image_import_id"), table_name="compute_jobs")
    op.drop_column("compute_jobs", "image_import_id")
    op.drop_table("image_imports")
