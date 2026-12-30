"""add a provider's fixed machine price and longest runtime, and queue priorities

Revision ID: a9c4e7d2b6f1
Revises: d4f8b2c6e1a9
Create Date: 2026-12-23 15:00:00.000000

All null at first: a provider keeps its defaults (`krater.providers.ProviderInfo`), and every job is Normal
(`krater.services.queue_priority`).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9c4e7d2b6f1"
down_revision: str | Sequence[str] | None = "d4f8b2c6e1a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_provider_settings", sa.Column("machine_hour_microusd", sa.Integer(), nullable=True))
    op.add_column("compute_provider_settings", sa.Column("max_runtime_minutes", sa.Integer(), nullable=True))
    op.add_column("project_compute_settings", sa.Column("queue_priority", sa.SmallInteger(), nullable=True))
    op.add_column("compute_jobs", sa.Column("queue_priority", sa.SmallInteger(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("compute_jobs", "queue_priority")
    op.drop_column("project_compute_settings", "queue_priority")
    op.drop_column("compute_provider_settings", "max_runtime_minutes")
    op.drop_column("compute_provider_settings", "machine_hour_microusd")
