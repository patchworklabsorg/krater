"""add stash_follows: the repositories Krater asks Stash to follow while a project is approved

Revision ID: c8e1f4a7b2d6
Revises: f6a1c9d3b5e7
Create Date: 2026-12-20 12:00:00.000000

`stash_follows` holds one row per project and URL. The services write what Stash should do (`action`) in the
same transaction as the change that calls for it, and the worker tells Stash. See docs/stash-integration.md
"Following the repository".

The `action` column's `sa.Enum(..., create_constraint=True)` attaches its own CHECK constraint, so there is no
separate `sa.CheckConstraint` here (see the initial schema migration).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e1f4a7b2d6"
down_revision: str | Sequence[str] | None = "f6a1c9d3b5e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "stash_follows",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("wanted", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "action",
            sa.Enum(
                "renew",
                "stop",
                name="stash_follow_action",
                native_enum=False,
                create_constraint=True,
                length=64,
            ),
            nullable=True,
        ),
        sa.Column("follow_id", sa.String(length=64), nullable=True),
        sa.Column("follow_state", sa.String(length=32), nullable=True),
        sa.Column("stop_reason", sa.String(length=32), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archives_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_archive_id", sa.String(length=64), nullable=True),
        sa.Column("timeline_url", sa.String(length=2048), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("empty_answers", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_stash_follows_project_id_projects")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stash_follows")),
        sa.UniqueConstraint("project_id", "url", name="uq_stash_follows_project_id_url"),
        sa.UniqueConstraint("seq", name=op.f("uq_stash_follows_seq")),
    )
    op.create_index(op.f("ix_stash_follows_project_id"), "stash_follows", ["project_id"], unique=False)
    op.create_index("ix_stash_follows_action_seq", "stash_follows", ["action", "seq"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_stash_follows_action_seq", table_name="stash_follows")
    op.drop_index(op.f("ix_stash_follows_project_id"), table_name="stash_follows")
    op.drop_table("stash_follows")
