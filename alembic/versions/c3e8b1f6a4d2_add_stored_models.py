"""models that jobs name: Krater keeps their weights, and machines get them before the command

Revision ID: c3e8b1f6a4d2
Revises: b7d4f2a9c1e6
Create Date: 2026-12-25 00:30:00.000000

See docs/compute/models.md. A release before this one never reads the table or the columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3e8b1f6a4d2"
down_revision: str | Sequence[str] | None = "b7d4f2a9c1e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "stored_models",
        sa.Column("source", sa.String(length=700), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("repo", sa.String(length=200), nullable=True),
        sa.Column("revision", sa.String(length=64), nullable=True),
        sa.Column("license", sa.String(length=100), nullable=True),
        sa.Column("project_id", sa.UUID(), nullable=True),
        sa.Column("files", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("done", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("total_bytes", sa.BigInteger(), nullable=False),
        sa.Column("fetched_bytes", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("layers", sa.Integer(), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint("state IN ('pending', 'ready', 'failed', 'removed')", name=op.f("ck_stored_models_state")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_stored_models_project_id_projects")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stored_models")),
        sa.UniqueConstraint("source", name=op.f("uq_stored_models_source")),
    )
    op.create_index(op.f("ix_stored_models_project_id"), "stored_models", ["project_id"], unique=False)
    op.add_column("compute_jobs", sa.Column("model_name", sa.String(length=300), nullable=True))
    op.add_column("compute_jobs", sa.Column("model_id", sa.UUID(), nullable=True))
    op.add_column("compute_jobs", sa.Column("model_share_bytes", sa.BigInteger(), nullable=True))
    op.add_column("compute_jobs", sa.Column("model_split", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_foreign_key(
        op.f("fk_compute_jobs_model_id_stored_models"), "compute_jobs", "stored_models", ["model_id"], ["id"]
    )
    op.create_index(op.f("ix_compute_jobs_model_id"), "compute_jobs", ["model_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_compute_jobs_model_id"), table_name="compute_jobs")
    op.drop_constraint(op.f("fk_compute_jobs_model_id_stored_models"), "compute_jobs", type_="foreignkey")
    op.drop_column("compute_jobs", "model_split")
    op.drop_column("compute_jobs", "model_share_bytes")
    op.drop_column("compute_jobs", "model_id")
    op.drop_column("compute_jobs", "model_name")
    op.drop_index(op.f("ix_stored_models_project_id"), table_name="stored_models")
    op.drop_table("stored_models")
