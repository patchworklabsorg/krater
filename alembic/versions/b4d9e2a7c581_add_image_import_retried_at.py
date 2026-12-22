"""add image_imports.retried_at

Revision ID: b4d9e2a7c581
Revises: c8a2f6d4b713
Create Date: 2026-12-22 03:00:00.000000

Set while an admin's "Try again" runs, so the worker builds the import with no job waiting for it
(krater.compute.image_import). The previous release never reads it.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4d9e2a7c581"
down_revision: str | Sequence[str] | None = "c8a2f6d4b713"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("image_imports", sa.Column("retried_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("image_imports", "retried_at")
