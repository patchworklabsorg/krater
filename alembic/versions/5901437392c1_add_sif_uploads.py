"""add sif_uploads: SIFs that a team uploads for its jobs

Revision ID: 5901437392c1
Revises: d207d1f9c845
Create Date: 2026-12-22 05:25:32.343909

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5901437392c1"
down_revision: str | Sequence[str] | None = "d207d1f9c845"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sif_uploads",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("uploaded_by_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("upload_id", sa.Text(), nullable=True),
        sa.Column("upload_bytes", sa.BigInteger(), nullable=True),
        sa.Column("said_sha256", sa.String(length=64), nullable=True),
        sa.Column("sif_key", sa.String(length=300), nullable=True),
        sa.Column("sif_sha256", sa.String(length=64), nullable=True),
        sa.Column("sif_bytes", sa.BigInteger(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "state <> 'ready' OR (sif_key IS NOT NULL AND sif_sha256 IS NOT NULL AND sif_bytes IS NOT NULL)",
            name=op.f("ck_sif_uploads_ready_has_sif"),
        ),
        sa.CheckConstraint(
            "state IN ('uploading', 'uploaded', 'ready', 'failed', 'deleted')", name=op.f("ck_sif_uploads_state")
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_sif_uploads_project_id_projects")),
        sa.ForeignKeyConstraint(["uploaded_by_id"], ["users.id"], name=op.f("fk_sif_uploads_uploaded_by_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sif_uploads")),
    )
    op.create_index(op.f("ix_sif_uploads_project_id"), "sif_uploads", ["project_id"], unique=False)
    op.create_index("ix_sif_uploads_state", "sif_uploads", ["state"], unique=False)
    op.add_column("compute_jobs", sa.Column("sif_upload_id", sa.UUID(), nullable=True))
    op.create_index(op.f("ix_compute_jobs_sif_upload_id"), "compute_jobs", ["sif_upload_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_compute_jobs_sif_upload_id_sif_uploads"), "compute_jobs", "sif_uploads", ["sif_upload_id"], ["id"]
    )
    op.add_column(
        "project_compute_settings",
        sa.Column("sif_uploads", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("project_compute_settings", "sif_uploads")
    op.drop_constraint(op.f("fk_compute_jobs_sif_upload_id_sif_uploads"), "compute_jobs", type_="foreignkey")
    op.drop_index(op.f("ix_compute_jobs_sif_upload_id"), table_name="compute_jobs")
    op.drop_column("compute_jobs", "sif_upload_id")
    op.drop_index("ix_sif_uploads_state", table_name="sif_uploads")
    op.drop_index(op.f("ix_sif_uploads_project_id"), table_name="sif_uploads")
    op.drop_table("sif_uploads")
