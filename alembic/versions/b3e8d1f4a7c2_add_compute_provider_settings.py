"""add per-provider compute settings and the price multiplier

Revision ID: b3e8d1f4a7c2
Revises: c8e2f4a6b9d3
Create Date: 2026-11-26 21:00:00.000000

`compute_provider_settings` holds what an admin sets for one provider: its own stop switch, the multiplier its prices
count against budgets at, its own transfer price cap and a per-project concurrency limit. No rows: every provider has
the defaults (1.00x, the global cap). Each rental keeps the multiplier it was rented at
(`compute_instances.price_multiplier_bp`, 10000 for every machine so far), and spend snapshots gain the spend at the
providers' own prices for the organization's caps (null: the same as the estimate).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3e8d1f4a7c2"
down_revision: str | Sequence[str] | None = "c8e2f4a6b9d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "compute_provider_settings",
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_mode", sa.String(length=16), nullable=True),
        sa.Column("paused_reason", sa.Text(), nullable=True),
        sa.Column("price_multiplier_bp", sa.Integer(), server_default="10000", nullable=False),
        sa.Column("transfer_cap_microusd_per_gb", sa.Integer(), nullable=True),
        sa.Column("max_concurrent_per_project", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.CheckConstraint(
            "price_multiplier_bp BETWEEN 100 AND 100000", name=op.f("ck_compute_provider_settings_multiplier_range")
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_id"], ["users.id"], name=op.f("fk_compute_provider_settings_updated_by_id_users")
        ),
        sa.PrimaryKeyConstraint("provider", name=op.f("pk_compute_provider_settings")),
    )
    op.add_column(
        "compute_instances", sa.Column("price_multiplier_bp", sa.Integer(), server_default="10000", nullable=False)
    )
    op.add_column("spend_snapshots", sa.Column("list_spend_cents", sa.Integer(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("spend_snapshots", "list_spend_cents")
    op.drop_column("compute_instances", "price_multiplier_bp")
    op.drop_table("compute_provider_settings")
