"""add monthly_report_sends: a month's reports an admin sends by hand


Revision ID: 2d8b61f0c4a7
Revises: 1ce4728ab2c9
Create Date: 2026-12-23 01:50:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2d8b61f0c4a7"
down_revision: str | Sequence[str] | None = "1ce4728ab2c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "monthly_report_sends",
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column(
            "audience",
            sa.Enum(
                "member",
                "guardian",
                "staff",
                name="report_audience",
                native_enum=False,
                create_constraint=True,
                length=64,
            ),
            nullable=False,
        ),
        sa.Column("requested_by_id", sa.UUID(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stopped", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["requested_by_id"], ["users.id"], name=op.f("fk_monthly_report_sends_requested_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_monthly_report_sends")),
    )
    op.create_index(
        "uq_monthly_report_sends_open",
        "monthly_report_sends",
        ["month", "audience"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("monthly_report_sends")
