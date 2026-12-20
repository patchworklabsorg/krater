"""add a search quota per provider, and the provider of each price sample

Revision ID: d4b8e2f6a9c3
Revises: c7f2a9e4d1b6
Create Date: 2026-11-27 01:00:00.000000

`provider_search_quota` keeps each provider's latest search quota, one row per provider, in place of the one-row
`vast_search_quota` (left unread until a later contract migration drops it; the first pass after this writes Vast's
row anew). `gpu_price_samples.provider` names whose market a sample is from; every sample so far is Vast's.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4b8e2f6a9c3"
down_revision: str | Sequence[str] | None = "c7f2a9e4d1b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "provider_search_quota",
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("limit_rows", sa.Integer(), nullable=False),
        sa.Column("remaining_rows", sa.Integer(), nullable=False),
        sa.Column("reset_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("low_alerted_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("exhausted_alerted_reset_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("provider", name=op.f("pk_provider_search_quota")),
    )
    op.add_column("gpu_price_samples", sa.Column("provider", sa.String(32), nullable=False, server_default="vast"))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("gpu_price_samples", "provider")
    op.drop_table("provider_search_quota")
