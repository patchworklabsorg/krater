"""which partner machines are lent to staging

Revision ID: c8f3a6e1b4d7
Revises: c4e8a2d6b9f3
Create Date: 2026-12-27 08:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8f3a6e1b4d7"
down_revision: str | Sequence[str] | None = "c4e8a2d6b9f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("partner_machines", sa.Column("loan", sa.String(16), nullable=True))
    op.add_column("partner_machines", sa.Column("lend_kind", sa.String(16), nullable=True))
    op.add_column("partner_machines", sa.Column("lend_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("partner_machines", sa.Column("lend_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    for column in ("lend_until", "lend_at", "lend_kind", "loan"):
        op.drop_column("partner_machines", column)
