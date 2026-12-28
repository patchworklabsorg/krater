"""a shell in a running job

Revision ID: f1c6a9d3b2e8
Revises: a1d7e4c9b2f6
Create Date: 2026-12-27 04:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1c6a9d3b2e8"
down_revision: str | Sequence[str] | None = "a1d7e4c9b2f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SETTINGS = ("shell_minutes", "shell_idle_minutes", "shell_max_mb")


def upgrade() -> None:
    """Upgrade schema."""
    off = sa.text("false")
    op.add_column("compute_instances", sa.Column("shell_offered", sa.Boolean(), server_default=off, nullable=False))
    op.add_column("partner_machines", sa.Column("shell_proven", sa.Boolean(), nullable=True))
    on = sa.text("true")
    op.add_column("project_compute_settings", sa.Column("shells", sa.Boolean(), server_default=on, nullable=False))
    op.add_column("compute_provider_settings", sa.Column("shells", sa.Boolean(), server_default=off, nullable=False))
    for name in _SETTINGS:
        op.add_column("compute_provider_settings", sa.Column(name, sa.Integer(), nullable=True))
    moment = sa.DateTime(timezone=True)
    op.create_table(
        "compute_shell_sessions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("job_id", sa.UUID(), nullable=False),
        sa.Column("instance_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("as_admin", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("key_fingerprints", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", moment, nullable=False),
        sa.Column("ends_at", moment, nullable=False),
        sa.Column("idle_seconds", sa.Integer(), nullable=False),
        sa.Column("max_bytes", sa.BigInteger(), nullable=False),
        sa.Column("checked_at", moment, nullable=False),
        sa.Column("member_ticket_hash", sa.String(length=64), nullable=True),
        sa.Column("member_ticket_expires_at", moment, nullable=True),
        sa.Column("member_joined_at", moment, nullable=True),
        sa.Column("runner_ticket_hash", sa.String(length=64), nullable=True),
        sa.Column("runner_ticket_expires_at", moment, nullable=True),
        sa.Column("runner_joined_at", moment, nullable=True),
        sa.Column("ended_at", moment, nullable=True),
        sa.Column("end_reason", sa.String(length=20), nullable=True),
        sa.Column("ended_by_id", sa.UUID(), nullable=True),
        sa.Column("bytes_in", sa.BigInteger(), nullable=True),
        sa.Column("bytes_out", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["job_id"], ["compute_jobs.id"], name=op.f("fk_compute_shell_sessions_job_id_compute_jobs")
        ),
        sa.ForeignKeyConstraint(
            ["instance_id"],
            ["compute_instances.id"],
            name=op.f("fk_compute_shell_sessions_instance_id_compute_instances"),
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_compute_shell_sessions_user_id_users")),
        sa.ForeignKeyConstraint(
            ["ended_by_id"], ["users.id"], name=op.f("fk_compute_shell_sessions_ended_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_compute_shell_sessions")),
        sa.UniqueConstraint("member_ticket_hash", name=op.f("uq_compute_shell_sessions_member_ticket_hash")),
        sa.UniqueConstraint("runner_ticket_hash", name=op.f("uq_compute_shell_sessions_runner_ticket_hash")),
    )
    op.create_index("ix_compute_shell_sessions_run_id_created_at", "compute_shell_sessions", ["run_id", "created_at"])
    op.create_index(
        "uq_compute_shell_sessions_open",
        "compute_shell_sessions",
        ["run_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("compute_shell_sessions")
    for name in (*_SETTINGS, "shells"):
        op.drop_column("compute_provider_settings", name)
    op.drop_column("project_compute_settings", "shells")
    op.drop_column("partner_machines", "shell_proven")
    op.drop_column("compute_instances", "shell_offered")
