"""machines of a partner's site pass models on to each other

Revision ID: b9e4c1a7d3f2
Revises: a6d2f9c3e7b4
Create Date: 2026-12-27 04:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b9e4c1a7d3f2"
down_revision: str | Sequence[str] | None = "a6d2f9c3e7b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("compute_provider_settings", sa.Column("share_port", sa.Integer(), nullable=True))
    op.add_column("partner_machines", sa.Column("share", postgresql.JSONB(none_as_null=True), nullable=True))
    op.add_column("stored_models", sa.Column("block_sums", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "partner_file_fetches",
        sa.Column("number", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("machine_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("file_id", sa.String(length=64), nullable=False),
        sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["machine_id"], ["partner_machines.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["partner_machines.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("number"),
        sa.UniqueConstraint("machine_id", "file_id", name="uq_partner_file_fetches_machine_file"),
    )
    op.create_index("ix_partner_file_fetches_file_id", "partner_file_fetches", ["file_id"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_partner_file_fetches_file_id", table_name="partner_file_fetches")
    op.drop_table("partner_file_fetches")
    op.drop_column("stored_models", "block_sums")
    op.drop_column("partner_machines", "share")
    op.drop_column("compute_provider_settings", "share_port")
