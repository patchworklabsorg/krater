"""add monthly reports: what each person was sent, partners' reports and contacts, and the settings


Revision ID: 1ce4728ab2c9
Revises: c7d2e9a4f1b8
Create Date: 2026-12-22 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "1ce4728ab2c9"
down_revision: str | Sequence[str] | None = "c7d2e9a4f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SETTINGS = ("member_reports_enabled", "guardian_reports_enabled", "staff_reports_enabled", "partner_reports_enabled")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=64)


def _now(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "partner_contacts",
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("added_by_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        _now("created_at"),
        sa.ForeignKeyConstraint(["added_by_id"], ["users.id"], name=op.f("fk_partner_contacts_added_by_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_partner_contacts")),
        sa.UniqueConstraint("source", "email", name="uq_partner_contacts_source_email"),
    )
    op.create_table(
        "partner_reports",
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("state", _enum("partner_report_state", "draft", "approved"), nullable=False),
        sa.Column("project_ids", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("note", sa.Text(), server_default="", nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("blocks", postgresql.JSONB(), nullable=False),
        sa.Column("saved_by_id", sa.UUID(), nullable=False),
        sa.Column("approved_by_id", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        _now("created_at"),
        _now("updated_at"),
        sa.ForeignKeyConstraint(["saved_by_id"], ["users.id"], name=op.f("fk_partner_reports_saved_by_id_users")),
        sa.ForeignKeyConstraint(["approved_by_id"], ["users.id"], name=op.f("fk_partner_reports_approved_by_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_partner_reports")),
        sa.UniqueConstraint("month", "source", name="uq_partner_reports_month_source"),
    )
    op.create_table(
        "monthly_reports",
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column(
            "kind",
            _enum("monthly_report_kind", "member", "guardian", "reviewer", "admin", "partner"),
            nullable=False,
        ),
        sa.Column("recipient", sa.String(length=64), nullable=False),
        sa.Column(
            "state",
            _enum("monthly_report_state", "waiting", "sent", "skipped", "nothing", "failed"),
            nullable=False,
        ),
        sa.Column("subject", sa.String(length=200), server_default="", nullable=False),
        sa.Column("blocks", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("partner_report_id", sa.UUID(), nullable=True),
        sa.Column("detail", sa.String(length=500), server_default="", nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        _now("created_at"),
        _now("updated_at"),
        sa.ForeignKeyConstraint(
            ["partner_report_id"],
            ["partner_reports.id"],
            name=op.f("fk_monthly_reports_partner_report_id_partner_reports"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_monthly_reports")),
        sa.UniqueConstraint("month", "kind", "recipient", name="uq_monthly_reports_month_kind_recipient"),
    )
    op.create_index("ix_monthly_reports_state_created_at", "monthly_reports", ["state", "created_at"])
    op.create_index("ix_monthly_reports_recipient", "monthly_reports", ["recipient"])
    op.create_index(op.f("ix_monthly_reports_partner_report_id"), "monthly_reports", ["partner_report_id"])
    for name in SETTINGS:
        op.add_column("site_settings", sa.Column(name, sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    for name in reversed(SETTINGS):
        op.drop_column("site_settings", name)
    op.drop_table("monthly_reports")
    op.drop_table("partner_reports")
    op.drop_table("partner_contacts")
