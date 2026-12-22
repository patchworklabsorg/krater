"""add past_projects: projects finished before Krater, for the public gallery


Revision ID: b6e2d9f4a1c7
Revises: 5901437392c1
Create Date: 2026-12-22 06:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b6e2d9f4a1c7"
down_revision: str | Sequence[str] | None = "5901437392c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _strings(name: str) -> sa.Column:
    return sa.Column(name, postgresql.ARRAY(sa.String()), server_default="{}", nullable=False)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "past_projects",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("summary", sa.Text(), server_default="", nullable=False),
        sa.Column("write_up", sa.Text(), server_default="", nullable=False),
        sa.Column("demo_url", sa.String(length=2048), nullable=True),
        sa.Column("repo_url", sa.String(length=2048), nullable=True),
        _strings("tags"),
        _strings("screenshot_keys"),
        _strings("image_keys"),
        sa.Column("finished_on", sa.Date(), nullable=True),
        _strings("credit_subs"),
        _strings("credit_names"),
        sa.Column("names_confirmed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], name=op.f("fk_past_projects_created_by_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_past_projects")),
    )
    op.create_index(op.f("ix_past_projects_created_by_id"), "past_projects", ["created_by_id"], unique=False)
    op.create_table(
        "past_project_invites",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("weave_sub", sa.String(length=64), nullable=False),
        sa.Column("invited_by_id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["invited_by_id"], ["users.id"], name=op.f("fk_past_project_invites_invited_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_past_project_invites")),
        sa.UniqueConstraint("weave_sub", name=op.f("uq_past_project_invites_weave_sub")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("past_project_invites")
    op.drop_index(op.f("ix_past_projects_created_by_id"), table_name="past_projects")

    op.drop_table("past_projects")
