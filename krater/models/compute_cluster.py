"""Cluster jobs: one job on several machines that start together and talk to each other (docs/compute/clusters.md).

A `ComputeCluster` is the job as its team sees it. Each of its machines is a `ComputeJob` row with the machine's number
(`cluster_number`, from 1), which has that machine's rental, log and files like any other job. The number stays with the
place in the cluster when another machine takes it over.

A `ComputeClusterLink` is what one machine tells Krater for the encrypted links between them. It has addresses on the
provider's own network, which only the cluster's machines and admins may see: never a log or a member's page. The rows
are deleted when the cluster ends.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from krater.db import Base
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.enums import ComputeClusterState, pg_enum
from krater.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from krater.models.compute_job import ComputeInstance, ComputeJob
    from krater.models.project import Project


class ComputeCluster(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "compute_clusters"
    __table_args__ = (
        sa.Index("ix_compute_clusters_state", "state"),
        sa.CheckConstraint("machines >= 2", name="machines"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("projects.id"), nullable=False, index=True
    )
    submitter_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    machines: Mapped[int] = mapped_column(sa.SmallInteger, nullable=False)
    # Stop once all its machines together have cost this much, in cents. The rows of its machines have no cap.
    max_spend_cents: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)

    state: Mapped[ComputeClusterState] = mapped_column(
        pg_enum(ComputeClusterState, name="compute_cluster_state"), nullable=False
    )
    state_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # Each time the machines link up and start their commands together is a round. A machine that is lost, or restarts,
    # begins the next one: every machine stops its command, makes new keys and joins again.
    round: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1, server_default="1")
    # When all machines had joined this round.
    round_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The newest step that every machine had a finished checkpoint of when this round began (`KRATER_RESUME_STEP`).
    resume_step: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    # What each round that started went on from, `[round, step]` (`krater.compute.cluster_copies.note_resume`): it says
    # which copies are of a run that was given up.
    resumes: Mapped[list[list[int]]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # Which machines get this round's step from where before it starts, and the copies that couldn't be had.
    fetch: Mapped[list[dict[str, int]]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    failed_copies: Mapped[list[list[int]]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # The step that its machines copy to each other now, and since when.
    copy_step: Mapped[int | None] = mapped_column(sa.BigInteger, nullable=True)
    copy_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # The machines that would replace the first one it loses, by their provider's ids: they get its image in advance.
    spares: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # Since when it is short of a machine that it had. It goes before everything else in the queue then.
    degraded_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # While it waits: how many machines Krater keeps free for it, and when the last of them is free at the latest.
    held_machines: Mapped[int | None] = mapped_column(sa.SmallInteger, nullable=True)
    starts_by: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # How many times all its commands started again after the first time.
    restarts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # When its end was written for the project's channel, as `ComputeJob.end_notified_at`.
    end_notified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    project: Mapped[Project] = relationship()
    members: Mapped[list[ComputeJob]] = relationship(back_populates="cluster", order_by="ComputeJob.cluster_number")

    @property
    def is_final(self) -> bool:
        return self.state in FINAL_CLUSTER_STATES

    @property
    def saving(self) -> bool:
        """It is over, and some of its machines still store their results."""
        return self.is_final and any(job.state not in FINISHED_JOB_STATES for job in self.members)

    @property
    def spend_cents(self) -> int:
        return sum(job.spend_cents or 0 for job in self.members)

    @property
    def hold_cents(self) -> int:
        return sum(job.hold_cents or 0 for job in self.members)

    def __repr__(self) -> str:
        return f"<ComputeCluster {self.id} {self.state.value} {self.machines} machines>"


FINAL_CLUSTER_STATES = frozenset(
    {ComputeClusterState.SUCCEEDED, ComputeClusterState.FAILED, ComputeClusterState.CANCELLED}
)


#: It has machines, or some of them.
ACTIVE_CLUSTER_STATES = frozenset(
    {ComputeClusterState.STARTING, ComputeClusterState.RUNNING, ComputeClusterState.REPLACING}
)


class ComputeClusterLink(Base):
    __tablename__ = "compute_cluster_links"

    instance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_instances.id"), primary_key=True
    )
    cluster_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), sa.ForeignKey("compute_clusters.id"), nullable=False, index=True
    )
    # The round it last joined, with a key made for that round.
    round: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    public_key: Mapped[str] = mapped_column(sa.String(44), nullable=False)
    # Its addresses on the provider's network: [{"address": "...", "prefix": 24, "mbps": 1000}].
    addresses: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    # The steps it has a finished checkpoint of.
    steps: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # Those of its number in Krater's storage, and the copies that it has of any number's: {"2": {"100": 1}} is machine
    # 2's step 100, taken in round 1.
    stored: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    copies: Mapped[dict[str, dict[str, int]]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    # Its runner can get a step from another machine, and it has room for others' copies.
    fetches: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default="false")
    keeps: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False, server_default="false")
    joined_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    # The numbers of the machines that it doesn't hear, since when there are any, and when it last said.
    silent: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    silent_since: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    reported_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # How its command ended in this round.
    exit_code: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    exited_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    # How fast data went over its links to the others, as it last said this round:
    # [{"machine": 2, "in_bps": 1.0, "out_bps": 1.0}], bytes per second. Only admins see it.
    speeds: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)

    instance: Mapped[ComputeInstance] = relationship()

    def __repr__(self) -> str:  # no address
        return f"<ComputeClusterLink instance={self.instance_id} round={self.round}>"
