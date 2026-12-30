"""add stash_last_archives, the archive Krater asks Stash for after it stops a follow

Revision ID: d4f8b2c6e1a9
Revises: c7d2e9a4f1b8
Create Date: 2026-12-23 12:30:00.000000

One row for each stop. A table of its own: `stash_archives` keeps one row per project and URL. See
docs/stash-integration.md "The last archive".
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4f8b2c6e1a9"
down_revision: str | Sequence[str] | None = "c7d2e9a4f1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "stash_last_archives",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "pending",
                "archived",
                "failed",
                "skipped",
                name="stash_archive_state",
                native_enum=False,
                create_constraint=True,
                length=64,
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("archive_id", sa.String(length=64), nullable=True),
        sa.Column("page_url", sa.String(length=2048), nullable=True),
        sa.Column("archive_status", sa.String(length=32), nullable=True),
        sa.Column("archive_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("problem_code", sa.String(length=32), nullable=True),
        sa.Column("problem_hint", sa.Text(), nullable=True),
        sa.Column("problem_message", sa.Text(), nullable=True),
        sa.Column("refresh_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], name=op.f("fk_stash_last_archives_project_id_projects")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stash_last_archives")),
        sa.UniqueConstraint("seq", name=op.f("uq_stash_last_archives_seq")),
    )
    op.create_index(op.f("ix_stash_last_archives_project_id"), "stash_last_archives", ["project_id"], unique=False)
    op.create_index("ix_stash_last_archives_state_seq", "stash_last_archives", ["state", "seq"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_stash_last_archives_state_seq", table_name="stash_last_archives")
    op.drop_index(op.f("ix_stash_last_archives_project_id"), table_name="stash_last_archives")
    op.drop_table("stash_last_archives")
