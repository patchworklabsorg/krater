"""a token of its own for each partner machine

Until now all machines of a site used the site's token. The machines that are there already may go on with it until
their agent asks for a token of its own, and get that one at once. A machine that comes later needs an admin's yes.

Revision ID: b9e4d7a2c6f3
Revises: d4a7c2f9b1e8
Create Date: 2026-12-23 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b9e4d7a2c6f3"
down_revision: str | Sequence[str] | None = "d4a7c2f9b1e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("partner_machines", sa.Column("token_sha256", sa.String(64), nullable=True))
    op.add_column("partner_machines", sa.Column("token_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("partner_machines", sa.Column("asked_sha256", sa.String(64), nullable=True))
    op.add_column("partner_machines", sa.Column("asked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("partner_machines", sa.Column("cancelled_sha256", sa.String(64), nullable=True))
    op.add_column("partner_machines", sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "partner_machines", sa.Column("site_token_ok", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_unique_constraint("uq_partner_machines_token_sha256", "partner_machines", ["token_sha256"])
    op.execute("UPDATE partner_machines SET site_token_ok = true")


def downgrade() -> None:
    op.drop_constraint("uq_partner_machines_token_sha256", "partner_machines", type_="unique")
    for column in (
        "site_token_ok",
        "refused_at",
        "cancelled_sha256",
        "asked_at",
        "asked_sha256",
        "token_at",
        "token_sha256",
    ):
        op.drop_column("partner_machines", column)
