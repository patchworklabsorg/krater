"""build definition files automatically: the wanted build, and an automatic build's machine

Revision ID: e9b3d7a1c4f6
Revises: d4f8b2c6e1a9
Create Date: 2026-12-23 20:00:00.000000

See docs/compute/definition-files.md "Automatic builds". A release before this one leaves these columns alone, and shows
an automatic build as one that an admin started by hand.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e9b3d7a1c4f6"
down_revision: str | Sequence[str] | None = "d4f8b2c6e1a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WANTED_BY = "fk_definition_files_build_wanted_by_id_users"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("definition_files", sa.Column("build_wanted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("definition_files", sa.Column("build_wanted_by_id", sa.UUID(), nullable=True))
    op.add_column("definition_files", sa.Column("build_wait", sa.Text(), nullable=True))
    op.add_column("definition_files", sa.Column("build_checked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key(op.f(WANTED_BY), "definition_files", "users", ["build_wanted_by_id"], ["id"])
    op.add_column("definition_builds", sa.Column("auto", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("definition_builds", sa.Column("attempt", sa.Integer(), server_default="1", nullable=False))
    op.add_column("definition_builds", sa.Column("stage", sa.String(length=32), nullable=True))
    op.add_column("definition_builds", sa.Column("stage_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("definition_builds", sa.Column("offer", sa.String(length=100), nullable=True))
    op.add_column(
        "definition_builds",
        sa.Column("unavailable", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
    )
    op.add_column("definition_builds", sa.Column("hourly_microusd", sa.BigInteger(), nullable=True))
    op.add_column("definition_builds", sa.Column("transfer_microusd_per_gb", sa.BigInteger(), nullable=True))
    op.add_column("definition_builds", sa.Column("accrued_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("definition_builds", sa.Column("cost_microusd", sa.BigInteger(), server_default="0", nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    for name in (
        *(
            "cost_microusd",
            "accrued_until",
            "transfer_microusd_per_gb",
            "hourly_microusd",
            "unavailable",
            "offer",
            "stage_at",
            "stage",
        ),
        *("attempt", "auto"),
    ):
        op.drop_column("definition_builds", name)
    op.drop_constraint(op.f(WANTED_BY), "definition_files", type_="foreignkey")
    for name in ("build_checked_at", "build_wait", "build_wanted_by_id", "build_wanted_at"):
        op.drop_column("definition_files", name)
