"""Krater Compute's live spend estimate.

Every scheduler pass, each instance that may be billing accrues its rented price for the time since the last pass:
disk from the moment it was created (the image pull bills disk only), and the GPU only while it was `running`
(spike, 2026-10-11: 0.194 h of GPU against 0.252 h of disk). A job's spend is the sum of its instances; a project's
spend is the sum of its jobs, written as a `SpendSnapshot` (`vast_estimate`) whenever it grows, so the project page,
the budget alerts and Quilt's `spend.recorded` events keep working as before.

Data transfer, which Vast bills per GB, comes in two parts: the image pull, priced once when the provider has the
machine (its compressed size at the host's price for data in), and what the container moves, which its runner
reports with each heartbeat (`krater.compute.runner_api`). Each pass prices the bytes reported since the last one
at the host's prices and adds them. Only increases are priced, never the running total, so after reconciliation
replaces an estimate with Vast's figure (which covers the data up to then), nothing is counted twice.

Each part is also kept on its own (`est_*_microusd`), for the breakdown against Vast's itemized charges. The estimate
only ever grows here; only reconciliation lowers a total (from a finished machine's final charges), and Quilt gets
that as `spend.corrected`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute.offers import bytes_cost_microusd
from krater.models import (
    ComputeCluster,
    ComputeClusterState,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeProviderSettings,
    Project,
    SpendSnapshot,
    SpendSource,
)
from krater.providers import pricing
from krater.services import budget, quilt_events

MICROUSD_PER_CENT = 10_000
SECONDS_PER_HOUR = 3600

#: Instance states that may be billing.
BILLING_STATES = (
    ComputeInstanceState.CREATING,
    ComputeInstanceState.PROVISIONING,
    ComputeInstanceState.RUNNING,
    ComputeInstanceState.PAUSED,
    ComputeInstanceState.STOPPED,
)


def ceil_div(numerator: int, denominator: int) -> int:
    """`numerator / denominator` rounded up, in integers: money never goes through a float."""
    return -(-numerator // denominator)


def list_microusd(instance: ComputeInstance, microusd: int | None = None) -> int:
    """`microusd` of `instance`'s (its accrued cost when not given) at the provider's own price: every figure on the
    row is the provider's price times the multiplier it was rented at. The organization's caps and the credit reserve
    guard real money, so they read this."""
    amount = instance.accrued_microusd if microusd is None else microusd
    return pricing.list_microusd(amount, instance.price_multiplier_bp)


def _bills_up_to_terminate(instance: ComputeInstance) -> bool:
    found = providers.info(instance.provider) if instance.provider else None
    return found is not None and found.bills_up_to_terminate


def gpu_billed_from(instance: ComputeInstance) -> datetime | None:
    """When the provider started billing the GPU, as far as Krater can tell, or `None` while it doesn't.

    Running, it bills. Before Krater has seen it running, a runner that started proves the machine is up: the runner
    only starts once it is (Lambda bills from its health checks passing, which a one-minute pass can miss; staging,
    2026-12-20: an H100 smoke test ran 2 minutes, Lambda billed them, and Krater counted none). A provider that bills
    up to the terminate call (`ProviderInfo.bills_up_to_terminate`) bills from then on, whatever state it's in."""
    up = min(
        (t for t in (instance.running_since, instance.runner_started_at) if t is not None),
        default=None,
    )
    if instance.state is ComputeInstanceState.RUNNING:
        return instance.created_at  # all of the time since the last accrual
    if instance.state is ComputeInstanceState.PROVISIONING and instance.runner_started_at is not None:
        return instance.runner_started_at
    if up is not None and instance.state in BILLING_STATES and _bills_up_to_terminate(instance):
        return up
    return None


def hourly_rate_microusd(instance: ComputeInstance) -> int:
    """What the instance costs per hour in its current state: disk always, the GPU while it bills
    (`gpu_billed_from`)."""
    if gpu_billed_from(instance) is not None:
        return instance.disk_microusd + instance.gpu_microusd
    return instance.disk_microusd


def accrue(session: Session, *, now: datetime) -> set[uuid.UUID]:
    """Add each billing instance's cost since it last accrued, at the rate of the state it was in. Call before the
    pass changes any instance's state. Returns the ids of the projects whose spend may have changed."""
    rows = session.scalars(
        sa.select(ComputeInstance).where(
            sa.or_(
                ComputeInstance.state.in_(BILLING_STATES),
                ComputeInstance.net_in_bytes > ComputeInstance.net_priced_in_bytes,
                ComputeInstance.net_out_bytes > ComputeInstance.net_priced_out_bytes,
            )
        )
    )
    waiting = _free_waits(session)
    touched_jobs: set[uuid.UUID] = set()
    for row in rows:
        if _accrue_image(row) | _accrue_bytes(row):
            touched_jobs.add(row.job_id)
        if row.state not in BILLING_STATES:
            continue
        start = row.accrued_until or row.created_at
        end = now
        if row.destroy_requested_at is not None and _bills_up_to_terminate(row):
            # Billing stops at the terminate call, though the machine is listed (`terminating`) for a while after.
            end = min(now, max(row.destroy_requested_at, start))
        if end <= start:
            continue
        if row.job_id in waiting:
            row.accrued_until = end  # neither its price nor its runtime
            continue
        seconds = (end - start).total_seconds()
        gpu_from = gpu_billed_from(row)
        gpu_seconds = 0.0 if gpu_from is None or gpu_from >= end else (end - max(gpu_from, start)).total_seconds()
        gpu = round(row.gpu_microusd * gpu_seconds / SECONDS_PER_HOUR)
        if gpu_seconds == seconds:
            total = round((row.disk_microusd + row.gpu_microusd) * seconds / SECONDS_PER_HOUR)
        else:
            total = round(row.disk_microusd * seconds / SECONDS_PER_HOUR) + gpu
        row.accrued_microusd += total
        row.est_gpu_microusd += min(gpu, total)
        row.est_disk_microusd += total - min(gpu, total)
        if row.state is ComputeInstanceState.RUNNING:
            row.run_seconds += round(seconds)
        row.accrued_until = end
        touched_jobs.add(row.job_id)
    if not touched_jobs:
        return set()

    session.flush()  # Krater's sessions don't autoflush, and the sums below must have what was just added
    totals = session.execute(
        sa.select(ComputeInstance.job_id, sa.func.sum(ComputeInstance.accrued_microusd))
        .where(ComputeInstance.job_id.in_(touched_jobs))
        .group_by(ComputeInstance.job_id)
    )
    projects: set[uuid.UUID] = set()
    for job_id, total in totals:
        job = session.get(ComputeJob, job_id)
        job.spend_cents = ceil_div(int(total or 0), MICROUSD_PER_CENT)
        projects.add(job.project_id)
    session.flush()
    return projects


def over_cap(session: Session, jobs: Iterable[ComputeJob], cap_cents: int | None) -> bool:
    """Whether `jobs` together have cost their spend cap. By the exact cost: `spend_cents` is rounded up, and one cent
    is several minutes of a cheap machine."""
    return cap_cents is not None and spent_microusd(session, jobs) >= cap_cents * MICROUSD_PER_CENT


def spent_microusd(session: Session, jobs: Iterable[ComputeJob]) -> int:
    """What `jobs` have cost on all their machines so far, as of the last `accrue`."""
    total = sa.select(sa.func.sum(ComputeInstance.accrued_microusd))
    return int(session.scalar(total.where(ComputeInstance.job_id.in_([job.id for job in jobs]))) or 0)


def _free_waits(session: Session) -> set[uuid.UUID]:
    """The jobs of clusters that wait for another machine, on a provider where an admin chose that this costs nothing
    and doesn't count towards the runtime (`ComputeProviderSettings.cluster_wait_is_free`)."""
    return set(
        session.scalars(
            sa.select(ComputeJob.id)
            .join(ComputeCluster, ComputeCluster.id == ComputeJob.cluster_id)
            .join(ComputeProviderSettings, ComputeProviderSettings.provider == ComputeCluster.provider)
            .where(
                ComputeCluster.state == ComputeClusterState.REPLACING,
                ComputeProviderSettings.cluster_wait_is_free.is_(True),
            )
        )
    )


#: States in which the provider has the machine, so its host is pulling (or has pulled) the image.
PULLED_STATES = (
    ComputeInstanceState.PROVISIONING,
    ComputeInstanceState.RUNNING,
    ComputeInstanceState.PAUSED,
    ComputeInstanceState.STOPPED,
)


def _accrue_image(row: ComputeInstance) -> bool:
    """Price the image pull once the provider has the machine (not at the create, which may never happen)."""
    if row.est_image_microusd or not row.image_bytes or row.state not in PULLED_STATES:
        return False
    cost = bytes_cost_microusd(row.image_bytes, row.transfer_in_microusd_per_gb)
    if cost <= 0:
        return False
    row.est_image_microusd = cost
    row.accrued_microusd += cost
    return True


def _accrue_bytes(row: ComputeInstance) -> bool:
    """Price the bytes the runner reported since the last pass. Returns whether anything was added."""
    added = False
    new_in = row.net_in_bytes - row.net_priced_in_bytes
    if new_in > 0:
        cost = bytes_cost_microusd(new_in, row.transfer_in_microusd_per_gb)
        row.est_transfer_in_microusd += cost
        row.accrued_microusd += cost
        row.net_priced_in_bytes = row.net_in_bytes
        added = True
    new_out = row.net_out_bytes - row.net_priced_out_bytes
    if new_out > 0:
        cost = bytes_cost_microusd(new_out, row.transfer_out_microusd_per_gb)
        row.est_transfer_out_microusd += cost
        row.accrued_microusd += cost
        row.net_priced_out_bytes = row.net_out_bytes
        added = True
    return added


def project_compute_spend_cents(session: Session, project: Project) -> int:
    """The project's compute spend, rounded up once: summing each job's rounded-up cents would add up to a cent per
    job (staging, 2026-10-11: 6 cents for $0.019 of charges across seven short jobs)."""
    total = session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(ComputeInstance.accrued_microusd), 0))
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeJob.project_id == project.id)
    )
    return ceil_div(int(total or 0), MICROUSD_PER_CENT)


def project_cash_spend_cents(session: Session, project: Project) -> int:
    """The project's compute spend paid in cash: every machine except those of providers funded otherwise
    (`providers.not_cash`), rounded up once. Quilt is told only this."""
    stmt = (
        sa.select(sa.func.coalesce(sa.func.sum(ComputeInstance.accrued_microusd), 0))
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeJob.project_id == project.id)
    )
    other = providers.not_cash()
    if other:
        stmt = stmt.where(ComputeInstance.provider.not_in(other))
    return ceil_div(int(session.scalar(stmt) or 0), MICROUSD_PER_CENT)


def project_list_spend_cents(session: Session, project: Project) -> int:
    """What the organization's caps count of the project's compute spend, rounded up once: the providers' own prices
    (`list_microusd`), and nothing for a provider that nobody bills (`providers.unbilled`)."""
    stmt = (
        sa.select(
            sa.func.coalesce(
                sa.func.sum(
                    # Half up, as `pricing.list_microusd` rounds each figure.
                    (ComputeInstance.accrued_microusd * 20_000 + ComputeInstance.price_multiplier_bp)
                    / (2 * ComputeInstance.price_multiplier_bp)
                ),
                0,
            )
        )
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeJob.project_id == project.id, ComputeInstance.provider.not_in(providers.unbilled()))
    )
    return ceil_div(int(session.scalar(stmt) or 0), MICROUSD_PER_CENT)


def record_snapshots(
    session: Session, project_ids: set[uuid.UUID], *, now: datetime, allow_lower: bool = False
) -> None:
    """Write a `vast_estimate` snapshot for each project whose compute spend changed from its latest snapshot, and
    queue the matching Quilt event. Only a rise, unless `allow_lower` (reconciliation, after finished machines' final
    charges came in under the estimate). A snapshot is also written when only the cash part moved (a credits
    machine's correction and a cash machine's rise in one pass), so Quilt's figure stays right."""
    for project_id in sorted(project_ids):
        project = session.get(Project, project_id)
        total = project_compute_spend_cents(session, project)
        cash = project_cash_spend_cents(session, project)
        latest = budget.latest_snapshot(session, project)
        latest_total = latest.estimated_spend_cents if latest is not None else 0
        latest_cash = latest.cash_cents if latest is not None else 0
        if total < latest_total and not allow_lower:
            continue
        if total == latest_total and (cash == latest_cash or (cash < latest_cash and not allow_lower)):
            continue
        listed = project_list_spend_cents(session, project)
        session.add(
            SpendSnapshot(
                project_id=project.id,
                estimated_spend_cents=total,
                # Kept only where a multiplier or a free provider makes it differ: the caps read it (`compute_halt`).
                list_spend_cents=listed if listed != total else None,
                # Kept only where credits spend makes it differ: what Quilt is told (`quilt_events`).
                cash_spend_cents=cash if cash != total else None,
                source=SpendSource.VAST_ESTIMATE,
                taken_at=now,
            )
        )
        session.flush()
        quilt_events.sync_project(session, project)


def next_minute_cents(session: Session, project: Project) -> int:
    """What the project's billing instances will cost over the next minute, rounded up."""
    rows = session.scalars(
        sa.select(ComputeInstance)
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeJob.project_id == project.id, ComputeInstance.state.in_(BILLING_STATES))
    )
    return ceil_div(sum(hourly_rate_microusd(row) for row in rows), 60 * MICROUSD_PER_CENT)
