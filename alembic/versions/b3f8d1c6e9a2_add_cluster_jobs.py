"""add cluster jobs: one job on several machines

Revision ID: b3f8d1c6e9a2
Revises: a9c4e7d2b6f1
Create Date: 2026-12-23 19:00:00.000000

`krater.models.compute_cluster`. No provider runs any until an admin sets `max_cluster_machines`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3f8d1c6e9a2"
down_revision: str | Sequence[str] | None = "a9c4e7d2b6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = ("queued", "starting", "running", "replacing", "succeeded", "failed", "cancelled")


def _when(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "compute_clusters",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("submitter_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("machines", sa.SmallInteger(), nullable=False),
        sa.Column("max_spend_cents", sa.Integer(), nullable=True),
        sa.Column(
            "state",
            sa.Enum(*STATES, name="compute_cluster_state", native_enum=False, create_constraint=True, length=64),
            nullable=False,
        ),
        sa.Column("state_reason", sa.Text(), nullable=True),
        sa.Column("round", sa.Integer(), server_default="1", nullable=False),
        _when("round_started_at"),
        sa.Column("resume_step", sa.BigInteger(), nullable=True),
        _when("degraded_at"),
        sa.Column("held_machines", sa.SmallInteger(), nullable=True),
        _when("starts_by"),
        sa.Column("restarts", sa.Integer(), server_default="0", nullable=False),
        _when("started_at"),
        _when("ended_at"),
        _when("end_notified_at"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("machines >= 2", name=op.f("ck_compute_clusters_machines")),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], name=op.f("fk_compute_clusters_project_id_projects")),
        sa.ForeignKeyConstraint(["submitter_id"], ["users.id"], name=op.f("fk_compute_clusters_submitter_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_compute_clusters")),
    )
    op.create_index(op.f("ix_compute_clusters_project_id"), "compute_clusters", ["project_id"])
    op.create_index("ix_compute_clusters_state", "compute_clusters", ["state"])
    op.create_table(
        "compute_cluster_links",
        sa.Column("instance_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cluster_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("public_key", sa.String(44), nullable=False),
        sa.Column("addresses", postgresql.JSONB(), nullable=False),
        sa.Column("steps", postgresql.JSONB(), server_default="[]", nullable=False),
        _when("joined_at", nullable=False),
        sa.Column("silent", postgresql.JSONB(), server_default="[]", nullable=False),
        _when("silent_since"),
        _when("reported_at"),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        _when("exited_at"),
        sa.ForeignKeyConstraint(
            ["cluster_id"], ["compute_clusters.id"], name=op.f("fk_compute_cluster_links_cluster_id_compute_clusters")
        ),
        sa.ForeignKeyConstraint(
            ["instance_id"],
            ["compute_instances.id"],
            name=op.f("fk_compute_cluster_links_instance_id_compute_instances"),
        ),
        sa.PrimaryKeyConstraint("instance_id", name=op.f("pk_compute_cluster_links")),
    )
    op.create_index(op.f("ix_compute_cluster_links_cluster_id"), "compute_cluster_links", ["cluster_id"])

    op.add_column("compute_jobs", sa.Column("cluster_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("compute_jobs", sa.Column("cluster_number", sa.SmallInteger(), nullable=True))
    op.add_column("compute_jobs", _when("made_room_at"))
    op.create_foreign_key(
        op.f("fk_compute_jobs_cluster_id_compute_clusters"), "compute_jobs", "compute_clusters", ["cluster_id"], ["id"]
    )
    op.create_unique_constraint(op.f("uq_compute_jobs_cluster_id"), "compute_jobs", ["cluster_id", "cluster_number"])
    op.create_check_constraint(
        op.f("ck_compute_jobs_cluster_member"), "compute_jobs", "(cluster_id IS NULL) = (cluster_number IS NULL)"
    )
    op.add_column("compute_instances", _when("make_room_at"))

    op.add_column("compute_provider_settings", sa.Column("max_cluster_machines", sa.Integer(), nullable=True))
    for name, default in (
        ("cluster_holds_machines", sa.true()),
        ("cluster_stops_to_replace", sa.true()),
        ("cluster_stops_to_start", sa.false()),
    ):
        op.add_column(
            "compute_provider_settings", sa.Column(name, sa.Boolean(), server_default=default, nullable=False)
        )
    op.add_column("partner_machines", _when("cluster_benched_at"))
    op.add_column("partner_machines", _when("cluster_cleared_at"))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("partner_machines", "cluster_cleared_at")
    op.drop_column("partner_machines", "cluster_benched_at")
    for name in (
        "cluster_stops_to_start",
        "cluster_stops_to_replace",
        "cluster_holds_machines",
        "max_cluster_machines",
    ):
        op.drop_column("compute_provider_settings", name)
    op.drop_column("compute_instances", "make_room_at")
    op.drop_constraint(op.f("ck_compute_jobs_cluster_member"), "compute_jobs", type_="check")
    op.drop_constraint(op.f("uq_compute_jobs_cluster_id"), "compute_jobs", type_="unique")
    op.drop_constraint(op.f("fk_compute_jobs_cluster_id_compute_clusters"), "compute_jobs", type_="foreignkey")
    for name in ("made_room_at", "cluster_number", "cluster_id"):
        op.drop_column("compute_jobs", name)
    op.drop_table("compute_cluster_links")
    op.drop_table("compute_clusters")
