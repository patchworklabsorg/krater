"""add projects.admin_test, for admins' test runs

Revision ID: d8e3f1a5b9c4
Revises: c7d2e9a4f1b8
Create Date: 2026-12-22 18:00:00.000000

An admin's own project for test jobs and boxes (`krater.services.admin_tests`), at most one per admin.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d8e3f1a5b9c4"
down_revision: str | Sequence[str] | None = "c7d2e9a4f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("projects", sa.Column("admin_test", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_index(
        "uq_projects_admin_test_submitter_id",
        "projects",
        ["submitter_id"],
        unique=True,
        postgresql_where=sa.text("admin_test"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("uq_projects_admin_test_submitter_id", table_name="projects")
    op.drop_column("projects", "admin_test")
