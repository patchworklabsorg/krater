"""add project_revisions.estimate_adjusted and full_estimate_adjusted: an admin's change to the compute a team asked for

Revision ID: c8e2f4a6b9d3
Revises: d3f7a2c9e4b1
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e2f4a6b9d3"
down_revision: str | Sequence[str] | None = "d3f7a2c9e4b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("project_revisions", sa.Column("estimate_adjusted", postgresql.JSONB(), nullable=True))
    op.add_column("project_revisions", sa.Column("full_estimate_adjusted", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("project_revisions", "full_estimate_adjusted")
    op.drop_column("project_revisions", "estimate_adjusted")
