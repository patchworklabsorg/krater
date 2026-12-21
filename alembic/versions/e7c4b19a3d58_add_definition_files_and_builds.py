"""add definition_files, definition_builds and compute_jobs.definition_build_id: a team's own Apptainer files

Revision ID: e7c4b19a3d58
Revises: d4a9e2c7f1b3
Create Date: 2026-12-21 17:27:12.311735

See krater.services.definition_files and docs/compute/definition-files.md. The previous release never reads these;
with `KRATER_COMPUTE_DEFINITION_FILES` off (the default) nothing writes them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7c4b19a3d58"
down_revision: str | Sequence[str] | None = "d4a9e2c7f1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "definition_files",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("hints", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("submitted_by_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by_id", sa.UUID(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending', 'approved', 'refused', 'revoked')", name=op.f("ck_definition_files_state")
        ),
        sa.ForeignKeyConstraint(["decided_by_id"], ["users.id"], name=op.f("fk_definition_files_decided_by_id_users")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_definition_files_project_id_projects")),
        sa.ForeignKeyConstraint(
            ["submitted_by_id"], ["users.id"], name=op.f("fk_definition_files_submitted_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_definition_files")),
        sa.UniqueConstraint("project_id", "version", name=op.f("uq_definition_files_project_id")),
    )
    op.create_index("ix_definition_files_state", "definition_files", ["state"], unique=False)
    op.create_table(
        "definition_builds",
        sa.Column("definition_id", sa.UUID(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("ticket_hash", sa.String(length=64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("builder_ref", sa.String(length=200), nullable=True),
        sa.Column("upload_id", sa.Text(), nullable=True),
        sa.Column("upload_bytes", sa.BigInteger(), nullable=True),
        sa.Column("sif_key", sa.String(length=300), nullable=True),
        sa.Column("sif_sha256", sa.String(length=64), nullable=True),
        sa.Column("sif_bytes", sa.BigInteger(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_by_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "state <> 'ready' OR (sif_key IS NOT NULL AND sif_sha256 IS NOT NULL AND sif_bytes IS NOT NULL)",
            name=op.f("ck_definition_builds_ready_has_sif"),
        ),
        sa.CheckConstraint(
            "state IN ('waiting', 'uploaded', 'ready', 'failed')", name=op.f("ck_definition_builds_state")
        ),
        sa.ForeignKeyConstraint(
            ["definition_id"], ["definition_files.id"], name=op.f("fk_definition_builds_definition_id_definition_files")
        ),
        sa.ForeignKeyConstraint(["started_by_id"], ["users.id"], name=op.f("fk_definition_builds_started_by_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_definition_builds")),
        sa.UniqueConstraint("ticket_hash", name=op.f("uq_definition_builds_ticket_hash")),
    )
    op.create_index(op.f("ix_definition_builds_definition_id"), "definition_builds", ["definition_id"], unique=False)
    op.create_index("ix_definition_builds_state", "definition_builds", ["state"], unique=False)
    op.create_index(
        "uq_definition_builds_open",
        "definition_builds",
        ["definition_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('waiting', 'uploaded')"),
    )
    op.add_column("compute_jobs", sa.Column("definition_build_id", sa.UUID(), nullable=True))
    op.create_index(op.f("ix_compute_jobs_definition_build_id"), "compute_jobs", ["definition_build_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_compute_jobs_definition_build_id_definition_builds"),
        "compute_jobs",
        "definition_builds",
        ["definition_build_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_compute_jobs_definition_build_id_definition_builds"), "compute_jobs", type_="foreignkey"
    )
    op.drop_index(op.f("ix_compute_jobs_definition_build_id"), table_name="compute_jobs")
    op.drop_column("compute_jobs", "definition_build_id")
    op.drop_index(
        "uq_definition_builds_open",
        table_name="definition_builds",
        postgresql_where=sa.text("state IN ('waiting', 'uploaded')"),
    )
    op.drop_index("ix_definition_builds_state", table_name="definition_builds")
    op.drop_index(op.f("ix_definition_builds_definition_id"), table_name="definition_builds")
    op.drop_table("definition_builds")
    op.drop_index("ix_definition_files_state", table_name="definition_files")
    op.drop_table("definition_files")
