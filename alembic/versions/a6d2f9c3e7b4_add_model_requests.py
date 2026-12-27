"""models that a project wants fetched before a job names them

Revision ID: a6d2f9c3e7b4
Revises: c4a8e2d6f1b9
Create Date: 2026-12-27 02:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a6d2f9c3e7b4"
down_revision: str | Sequence[str] | None = "c4a8e2d6f1b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "model_requests",
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requested_by_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["model_id"], ["stored_models.id"]),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.ForeignKeyConstraint(["requested_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id", "model_id", name="uq_model_requests_project_model"),
    )
    op.create_index("ix_model_requests_model_id", "model_requests", ["model_id"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_model_requests_model_id", table_name="model_requests")
    op.drop_table("model_requests")
