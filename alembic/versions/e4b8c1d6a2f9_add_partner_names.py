"""add partner_names, what admins call each partner

Revision ID: e4b8c1d6a2f9
Revises: c7d2e9a4f1b8
Create Date: 2026-12-23 00:30:00.000000

See docs/compute/partner.md "Sites and their codes".
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4b8c1d6a2f9"
down_revision: str | Sequence[str] | None = "c7d2e9a4f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "partner_names",
        sa.Column("site_code", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.PrimaryKeyConstraint("site_code", name=op.f("pk_partner_names")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("partner_names")
