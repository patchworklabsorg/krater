"""CPU-only jobs: cores and memory on a job, and a shape CHECK that lets `num_gpus` be 0

Revision ID: f6a1c9d3b5e7
Revises: e5c9f3a7b2d4
Create Date: 2026-11-27 12:00:00.000000

A job with `num_gpus = 0` runs on a CPU-only machine (docs/compute/multi-cloud.md section 4.9) and must give
`cpu_cores`; a GPU job may give it, and `memory_gb`, as minimums. Both columns are nullable: the previous release
doesn't set them, and a job without them is as every job so far. The old CHECK (`ck_compute_jobs_shape`) refuses
`num_gpus = 0`, so the new one (`ck_compute_jobs_job_shape`) is added and the old one dropped. `cpu_cores IS NOT
NULL` is spelled out: a NULL in a CHECK passes, and a CPU job without cores must not.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f6a1c9d3b5e7"
down_revision: str | Sequence[str] | None = "e5c9f3a7b2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_SHAPE = (
    "num_gpus >= 0 AND disk_gb >= 1 AND max_runtime_minutes >= 1"
    " AND (num_gpus >= 1 OR (cpu_cores IS NOT NULL AND cpu_cores >= 1))"
)
OLD_SHAPE = "num_gpus >= 1 AND disk_gb >= 1 AND max_runtime_minutes >= 1"


def upgrade() -> None:
    """Upgrade schema."""
    # krater: contract-migration (loosens a CHECK; the previous release never writes num_gpus = 0)
    op.add_column("compute_jobs", sa.Column("cpu_cores", sa.Integer(), nullable=True))
    op.add_column("compute_jobs", sa.Column("memory_gb", sa.Integer(), nullable=True))
    op.create_check_constraint(op.f("ck_compute_jobs_job_shape"), "compute_jobs", NEW_SHAPE)
    op.drop_constraint(op.f("ck_compute_jobs_shape"), "compute_jobs", type_="check")


def downgrade() -> None:
    """Downgrade schema."""
    # Fails while a CPU job exists: the old shape has no room for one.
    op.create_check_constraint(op.f("ck_compute_jobs_shape"), "compute_jobs", OLD_SHAPE)
    op.drop_constraint(op.f("ck_compute_jobs_job_shape"), "compute_jobs", type_="check")
    op.drop_column("compute_jobs", "memory_gb")
    op.drop_column("compute_jobs", "cpu_cores")
