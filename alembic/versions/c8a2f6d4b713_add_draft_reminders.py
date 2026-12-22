"""add draft reminders and their settings

Revision ID: c8a2f6d4b713
Revises: c3d7e1f5a902
Create Date: 2026-12-22 15:00:00.000000

`draft_reminders`: one row per reminder of an unsubmitted draft, written before its messages go out
(`krater.services.draft_reminders`). The `draft_reminder*` columns of `site_settings` are how admins turn them on (they
start off) and set the idle days and the most reminders per draft.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8a2f6d4b713"
down_revision: str | Sequence[str] | None = "c3d7e1f5a902"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "site_settings",
        sa.Column("draft_reminders_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "site_settings", sa.Column("draft_reminder_idle_days", sa.Integer(), server_default="7", nullable=False)
    )
    op.add_column("site_settings", sa.Column("draft_reminder_max", sa.Integer(), server_default="3", nullable=False))
    op.create_table(
        "draft_reminders",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("revision_id", sa.UUID(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("delivered", sa.Integer(), server_default="0", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_draft_reminders_project_id_projects")),
        sa.ForeignKeyConstraint(
            ["revision_id"], ["project_revisions.id"], name=op.f("fk_draft_reminders_revision_id_project_revisions")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_draft_reminders")),
        sa.UniqueConstraint("revision_id", "number", name="uq_draft_reminders_revision_id_number"),
    )
    op.create_index(op.f("ix_draft_reminders_project_id"), "draft_reminders", ["project_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_draft_reminders_project_id"), table_name="draft_reminders")
    op.drop_table("draft_reminders")
    op.drop_column("site_settings", "draft_reminder_max")
    op.drop_column("site_settings", "draft_reminder_idle_days")
    op.drop_column("site_settings", "draft_reminders_enabled")
