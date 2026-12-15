"""add project_revisions.links: other links of a submission (slides, a paper, a video)

Revision ID: a7c3e9f2b5d1
Revises: e6a2c9d4f1b8
Create Date: 2026-12-14 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e9f2b5d1"
down_revision: str | Sequence[str] | None = "e6a2c9d4f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project_revisions",
        sa.Column("links", postgresql.ARRAY(sa.String()), server_default="{}", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("project_revisions", "links")
