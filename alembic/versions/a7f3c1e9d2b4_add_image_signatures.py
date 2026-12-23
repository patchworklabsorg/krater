"""add image signatures

Revision ID: a7f3c1e9d2b4
Revises: c7d2e9a4f1b8
Create Date: 2026-12-23 12:00:00.000000

`signing_key` is the key that signed the SIF with the sha256 `signed_sha256`, and `unsigned_sha256` the sha256 of a
team's own SIF before Krater signed it. `compute_instances.sif_sha256` is the SIF that a machine got.
`partner_machines.image_keys` are the keys that a machine checks signatures against. See docs/compute/images.md
"Signing".
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7f3c1e9d2b4"
down_revision: str | Sequence[str] | None = "c7d2e9a4f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    for table in ("image_imports", "definition_builds", "sif_uploads"):
        op.add_column(table, sa.Column("signing_key", sa.String(length=64), nullable=True))
        op.add_column(table, sa.Column("signed_sha256", sa.String(length=64), nullable=True))
    for table in ("definition_builds", "sif_uploads"):
        op.add_column(table, sa.Column("unsigned_sha256", sa.String(length=64), nullable=True))
    op.add_column("compute_instances", sa.Column("sif_sha256", sa.String(length=64), nullable=True))
    op.add_column(
        "partner_machines",
        sa.Column("image_keys", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("partner_machines", "image_keys")
    op.drop_column("compute_instances", "sif_sha256")
    for table in ("sif_uploads", "definition_builds"):
        op.drop_column(table, "unsigned_sha256")
    for table in ("sif_uploads", "definition_builds", "image_imports"):
        op.drop_column(table, "signed_sha256")
        op.drop_column(table, "signing_key")
