"""add result_archives: the staff-only copy of a completed project's results, and jobs marked as final runs

Revision ID: d4a7c2e9b1f3
Revises: c8e1f4a7b2d6
Create Date: 2026-12-21 23:00:00.000000

See docs/compute/result-archive.md. The `state` column's `sa.Enum(..., create_constraint=True)` attaches its own CHECK
constraint, so there is no separate `sa.CheckConstraint` here (see the initial schema migration).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4a7c2e9b1f3"
down_revision: str | Sequence[str] | None = "c8e1f4a7b2d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_jobs", sa.Column("final_run_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "result_archives",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "pending",
                "needs_decision",
                "archived",
                "removed",
                name="result_archive_state",
                native_enum=False,
                create_constraint=True,
                length=64,
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("allow_over_cap", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("final_runs_only", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("measured_bytes", sa.BigInteger(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_result_archives_project_id_projects")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_result_archives")),
        sa.UniqueConstraint("project_id", name=op.f("uq_result_archives_project_id")),
    )
    op.create_table(
        "result_archive_files",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("archive_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=1024), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["archive_id"], ["result_archives.id"], name=op.f("fk_result_archive_files_archive_id_result_archives")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_result_archive_files")),
        sa.UniqueConstraint("archive_id", "name", name="uq_result_archive_files_archive_id_name"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("result_archive_files")
    op.drop_table("result_archives")
    op.drop_column("compute_jobs", "final_run_at")
