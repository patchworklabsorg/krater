"""The scheduler's part of a cluster job (docs/compute/clusters.md "The queue"): it starts on all its machines at once,
gets another machine for one it lost, and says what is held or stopped for it. `krater.compute.cluster_plan` chooses the
machines; `krater.compute.clusters` has the rules between the machines once they run.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import clusters, offers, sif, spend
from krater.compute.cluster_plan import CLEARING, Machine, Need, Placement, Work, place
from krater.compute.spend import MICROUSD_PER_CENT
from krater.models import (
    ComputeCluster,
    ComputeClusterState,
    ComputeEvent,
    ComputeInstance,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    Project,
)
from krater.models.compute_cluster import ACTIVE_CLUSTER_STATES
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.providers.types import SEARCH_RESULT_CAP, ClusterMachine, OfferQuery
from krater.services import (
    audit,
    budget,
    compute_jobs,
    job_models,
    provider_settings,
    queue_priority,
    saved_files,
    smoke,
)
from krater.services.launch_rules import hourly_cap_cents

if TYPE_CHECKING:
    from krater.compute.scheduler import Scheduler

logger = logging.getLogger(__name__)

#: To start a cluster, jobs are stopped only when they ran this long, and not this often within the window.
STOP_AFTER = timedelta(hours=1)
STOPS_MAX, STOPS_WINDOW = 2, timedelta(hours=24)
#: How many machines get a running cluster's image in advance.
SPARES = 2
#: The event of a job that is told to make room.
ASKED = "asked_to_make_room"


def start(sched: Scheduler, cluster_id: uuid.UUID, taken: set[str]) -> bool:
    """Try to give the cluster the machines it is short of. Returns what `Scheduler._start_one` does."""
    session, now = sched.session, sched.now
    # Weave may take long to answer, and its machines can't join while the cluster is locked: `may_start` finds this.
    sched.ask_weave(session.get(ComputeCluster, cluster_id).project)
    cluster = clusters.lock(session, cluster_id)
    members = clusters.members_of(session, cluster)
    missing = [job for job in members if job.state is ComputeJobState.QUEUED]
    replacing = cluster.state is ComputeClusterState.REPLACING
    if not missing or not (replacing or cluster.state is ComputeClusterState.QUEUED):
        return False  # its machines get ready, or it is over
    cluster.held_machines = cluster.starts_by = None
    rows = [row for job in members if (row := clusters.current(job)) is not None]
    # It gave its machines back, and some of them still save. It can't start, but those that are free are kept for it.
    leaving = not replacing and len(missing) < len(members)
    if not leaving and any(row.stop_requested_at is not None or row.make_room_at is not None for row in rows):
        return False
    lead = missing[0]

    def wait(reason: str) -> bool:
        if leaving:
            return False  # its reason says that it gives them back
        if not replacing:
            cluster.state_reason = reason
        for job in missing:
            job.state_reason = reason
        return False

    if not replacing:  # one that lost a machine runs on
        blocked = provider_settings.lets_cluster(session, cluster.project, sched.provider, cluster.machines)
        if blocked is not None:
            lead.held_since = lead.held_since or now  # `may_start`: its max wait is for machines, not for this
            return wait(blocked)
    if not sched.may_start(lead):
        if lead.state is ComputeJobState.QUEUED:
            wait(lead.state_reason or "Waiting.")
        return False
    if (other := _other_cluster(session, cluster)) is not None:
        return wait(f"Waiting: the project runs one cluster at a time, and {other.name} isn't over.")
    rate = provider_settings.machine_rate(session, sched.provider.name)
    if rate is not None:
        for job in missing:
            job.target_microusd = job.max_microusd = rate
    plan = sched._plan(lead)
    if plan is None and not replacing:
        hours = lead.max_wait_minutes / 60
        words = f"{cluster.machines} machines weren't free at once within {hours:g} hours."
        clusters.end(session, cluster, ComputeClusterState.CANCELLED, words, now=now)
        return False
    if rate is not None and not leaving and (short := _short_of(sched, cluster, lead, len(missing) * rate)[1]):
        return wait(short)  # before any machine is held or any job stopped for it
    rental_type, limit = plan or ("bid", lead.max_microusd)
    policy = sched._policy(cluster.project)
    cap = hourly_cap_cents(cluster.project, sched.settings) * MICROUSD_PER_CENT
    if often := clusters.often_lost(session, sched.provider.name, now=now):
        sched.client.bench(often)
    query = _query(sched, missing, rental_type=rental_type, price_microusd=min(limit, cap))
    found = _fitting(sched, query, taken=taken)
    work = _work(session, found.values(), now=now)
    settings = sched.provider_settings
    need = Need(
        machines=cluster.machines if leaving else len(missing),
        priority=queue_priority.of_job(session, lead),
        site=_site(rows),
        stop_jobs=settings.cluster_stops_to_replace if replacing else settings.cluster_stops_to_start,
        stop_after=timedelta(0) if replacing else STOP_AFTER,
        spare=frozenset() if replacing else _stopped_often(session, now=now),
        keep_some=replacing,
    )
    own = {row.provider_machine_id for row in rows} if replacing else set()
    kept = job_models.machines_that_kept(session, lead, now=now)
    machines = [_machine(each, work, cluster, kept) for name, each in found.items() if name not in own]
    lost = clusters.lost_by(session, cluster, now=now)
    placement = place((machine for machine in machines if machine.id not in lost), need, now=now)
    if not placement.start and lost:
        again = place(machines, need, now=now)
        placement = again if again.start or len(placement.hold) < need.machines else placement
    if leaving and placement.start:
        placement = Placement(hold=placement.start, starts_by=now)
    if not placement.start:
        if _hold(sched, cluster, placement, replacing=replacing):
            cluster.held_machines, cluster.starts_by = len(placement.hold), placement.starts_by
        # A lent machine is back within minutes, so it is asked for only when the others are free by then, too.
        if placement.starts_by is None or placement.starts_by <= now + CLEARING:
            sched.client.recall(placement.hold)
        sched.lacks_machines = True
        reason = _waiting(need, placement, replacing=replacing, now=now)
        if len(placement.hold) < need.machines:
            reason += sched.client.without_room(query, cluster=True).words(lead.disk_gb)
        return wait(reason)

    choices = []
    last = clusters.last_machines(session, cluster)
    if not last and (before := job_models.split_before(session, cluster, now=now)) is not None:
        last = clusters.last_machines(session, before)
    for name in _by_number(missing, placement.start, last):
        offer = sched.budget_offer(found[name].offer)
        choice = offers.choose(
            [offer],
            rental_type=rental_type,
            disk_gb=lead.disk_gb,
            margin_percent=sched._bid_margin(policy),
            limit_microusd=min(limit, cap),
            max_microusd=min(lead.max_microusd, cap),
            several_models=False,
            transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
        )
        if choice is None:
            return wait("Waiting: its machines cost more an hour than the project's hourly cap.")
        choices.append(choice)
    session.execute(sa.select(Project.id).where(Project.id == cluster.project_id).with_for_update())
    available, short = _short_of(sched, cluster, lead, sum(choice.full_microusd for choice in choices))
    if short is not None:
        return wait(short)
    run_cents = max(
        spend.ceil_div(choice.full_microusd * smoke.runtime_cap_minutes(lead), 60 * MICROUSD_PER_CENT)
        for choice in choices
    )
    if not replacing:
        cluster.state = ComputeClusterState.STARTING
        cluster.state_reason = f"It has its {cluster.machines} machines. They download the image and get ready."
    stop = sched.rent_all(
        list(zip(missing, choices, strict=True)),
        hold_cents=min(run_cents, available // len(choices)),
        taken=taken,
        limit_microusd=limit,
    )
    if not replacing and all(job.state is ComputeJobState.QUEUED for job in missing):
        cluster.state, cluster.state_reason = ComputeClusterState.QUEUED, missing[0].state_reason
    return stop


def _short_of(
    sched: Scheduler, cluster: ComputeCluster, lead: ComputeJob, hour_microusd: int
) -> tuple[int, str | None]:
    """The project's free budget in cents, and why it isn't enough for an hour of the machines that are missing."""
    available = budget.remaining_cents(sched.session, cluster.project) - sched._held_cents(
        cluster.project, exclude=lead
    )
    hour_cents = spend.ceil_div(hour_microusd, MICROUSD_PER_CENT)
    if available >= hour_cents:
        return available, None
    missing = sum(job.state is ComputeJobState.QUEUED for job in cluster.members)
    return available, (
        f"Waiting for budget: one hour of {missing} machines needs ${hour_cents / 100:,.2f}, "
        f"${max(available, 0) / 100:,.2f} is free."
    )


def _query(sched: Scheduler, jobs: list[ComputeJob], *, rental_type: str, price_microusd: int) -> OfferQuery:
    """The search for machines that could each take the place of one of `jobs`."""
    lead = jobs[0]
    policy = sched._policy(lead.project)
    source = sif.source(lead)
    query = offers.shape_query(
        rental_type=rental_type,
        gpu_names=tuple(lead.gpu_names),
        min_gpu_ram_gb=lead.min_gpu_ram_gb,
        # Once a job had a machine, as many as that one had (`Scheduler._prepare_rental`). They may differ, and the
        # cluster must be able to start again where it ran.
        num_gpus=min(job.num_gpus for job in jobs),
        disk_gb=lead.disk_gb,
        box=False,
        reliability_floor=policy.reliability_floor,
        transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
        limit=SEARCH_RESULT_CAP,
        max_price_microusd=price_microusd,
        min_cuda_major=lead.min_cuda_major,
        multiplier_bp=sched.provider_settings.price_multiplier_bp,
        min_cpu_cores=lead.cpu_cores,
        min_memory_gb=lead.memory_gb,
        image_key=source.signed_by if source is not None else None,
        must_verify=source is not None and bool(sched.settings.compute_image_signing_keys),
    )
    return sif.on_disk(query, lead)


def _fitting(sched: Scheduler, query: OfferQuery, *, taken: set[str]) -> dict[str, ClusterMachine]:
    """The machines that `query` finds, by id, but for those held for another cluster or for a job that moves."""
    bad = sched._bad_machines()
    return {
        machine.offer.machine_id: machine
        for machine in sched.client.cluster_machines(query)
        if machine.offer.machine_id not in bad | set(sched.held_machines) | set(sched.moving_to)
        and machine.offer.id not in taken
    }


def name_spares(sched: Scheduler) -> None:
    """For each cluster that has its machines, the ones that would replace the first it loses. They download its image
    in advance (`krater.partner.agent`), so that the cluster waits for minutes less. They are found as a replacement is,
    and named only: whatever runs on them runs on, and any other job may start there."""
    session, now = sched.session, sched.now
    stmt = sa.select(ComputeCluster).where(
        ComputeCluster.provider == sched.provider.name,
        ComputeCluster.state.in_([ComputeClusterState.STARTING, ComputeClusterState.RUNNING]),
    )
    for cluster in session.scalars(stmt.order_by(ComputeCluster.created_at)):
        members = clusters.members_of(session, cluster)
        lead, spares = members[0], []
        if sif.for_job(lead) is not None:
            rows = [row for job in members if (row := clusters.current(job)) is not None]
            cap = hourly_cap_cents(cluster.project, sched.settings) * MICROUSD_PER_CENT
            price = min(lead.max_microusd, cap)
            query = _query(sched, members, rental_type="bid", price_microusd=price)
            found = _fitting(sched, query, taken=set())

            theirs = {row.provider_machine_id for row in rows} | clusters.lost_by(session, cluster, now=now)
            work = _work(session, found.values(), now=now)
            kept = job_models.machines_that_kept(session, lead, now=now)
            machines = [
                _machine(each, work, cluster, kept)
                for name, each in found.items()
                if name not in theirs and not each.lent
            ]
            need = Need(
                machines=1,
                priority=queue_priority.of_job(session, lead),
                site=_site(rows),
                stop_jobs=sched.provider_settings.cluster_stops_to_replace,
            )
            while len(spares) < SPARES:
                plan = place((each for each in machines if each.id not in spares), need, now=now)
                if not (next_one := plan.start or plan.hold):
                    break
                spares.append(next_one[0])
        if spares != cluster.spares:
            cluster.spares = spares
    session.flush()


def _by_number(missing: list, machines: tuple[str, ...], last: dict[int, str]) -> list[str]:
    """The machines in the order of the numbers that they get: each number goes where it was, if it can, because its
    checkpoints, or its layers of the model, may still be there."""
    left, places = list(machines), {}
    for job in missing:
        if last.get(job.cluster_number) in left:
            places[job.cluster_number] = last[job.cluster_number]
            left.remove(last[job.cluster_number])
    return [places.get(job.cluster_number) or left.pop(0) for job in missing]


def _site(rows: list[ComputeInstance]) -> str | None:
    """The site of the machines that the cluster has. A machine's id is `<site>/<machine>`."""
    return next((row.provider_machine_id.partition("/")[0] for row in rows if row.provider_machine_id), None)


def _other_cluster(session: Session, cluster: ComputeCluster) -> ComputeCluster | None:
    return session.scalar(
        sa.select(ComputeCluster)
        .where(
            ComputeCluster.project_id == cluster.project_id,
            ComputeCluster.id != cluster.id,
            ComputeCluster.state.in_(ACTIVE_CLUSTER_STATES),
        )
        .limit(1)
    )


def _work(session: Session, machines, *, now: datetime) -> dict[str, tuple[ComputeInstance, Work]]:
    """What runs on the machines, by its rental's label."""
    labels = [label for machine in machines for label in machine.labels]
    out = {}
    for row in session.scalars(sa.select(ComputeInstance).where(ComputeInstance.label.in_(labels))):
        job = row.job
        left = timedelta(minutes=smoke.runtime_cap_minutes(job)) - timedelta(seconds=row.run_seconds)
        out[row.label] = (
            row,
            Work(
                job_id=job.id,
                priority=queue_priority.of_job(session, job),
                running_since=row.running_since or row.created_at,
                ends_by=now + max(left, timedelta()),
                may_stop=job.kind is ComputeJobKind.JOB and job.cluster_id is None,
            ),
        )
    return out


def _machine(
    found: ClusterMachine,
    work: dict[str, tuple[ComputeInstance, Work]],
    cluster: ComputeCluster,
    kept: set[str],
) -> Machine:
    """`kept`: the machines that probably have the cluster's model or large inputs."""
    image = sif.for_job(cluster.members[0])
    known = [work[label] for label in found.labels if label in work]
    leaving = [
        row.make_room_at is not None or row.destroy_requested_at is not None or row.job.state in FINISHED_JOB_STATES
        for row, _ in known
    ]
    stays = tuple(each for (_, each), leaves in zip(known, leaving, strict=True) if not leaves)
    # A rental Krater has no row for is swept in the next pass.
    clearing = found.clearing or any(leaving) or len(known) < len(found.labels)
    name = found.offer.machine_id or found.offer.id
    if str(cluster.id) in found.clusters:
        rank = 0
    else:
        rank = 4 - 2 * (name in kept) - (image is not None and image.sha256 in found.images)
    return Machine(
        id=name,
        site=found.site,
        work=stays,
        clearing=clearing,
        rank=rank,
    )


def _stopped_often(session: Session, *, now: datetime) -> frozenset[uuid.UUID]:
    session.flush()
    return frozenset(
        session.scalars(
            sa.select(ComputeEvent.job_id)
            .where(ComputeEvent.kind == ASKED, ComputeEvent.at >= now - STOPS_WINDOW)
            .group_by(ComputeEvent.job_id)
            .having(sa.func.count() >= STOPS_MAX)
        )
    )


def _hold(sched: Scheduler, cluster: ComputeCluster, placement: Placement, *, replacing: bool) -> bool:
    """Keep machines free for the cluster and tell jobs to make room. One cluster at a time has machines held, the first
    in line, except that one that lost a machine always has. Returns whether this one has."""
    if not placement.hold:
        return False
    first = not sched.held_machines
    holds = bool(replacing or placement.stop or (first and sched.provider_settings.cluster_holds_machines))
    if holds:
        sched.held_machines.update(dict.fromkeys(placement.hold, placement.starts_by))
    if not placement.stop:
        return holds
    rows = sched.session.scalars(
        sa.select(ComputeInstance).where(
            ComputeInstance.job_id.in_(placement.stop),
            ComputeInstance.destroy_requested_at.is_(None),
            ComputeInstance.destroyed_at.is_(None),
            ComputeInstance.make_room_at.is_(None),
        )
    )
    for row in rows:
        if not sched._still_active(row.job):
            continue
        row.make_room_at = sched.now
        words = "Krater needs the machine for a cluster. The job saves, then goes on when a machine is free."
        clusters.event(sched.session, row.job, ASKED, words, now=sched.now, instance=row, cluster_id=str(cluster.id))
        logger.info("krater.compute: job %s makes room for cluster %s", row.job_id, cluster.id)
    return holds


def _waiting(need: Need, placement: Placement, *, replacing: bool, now: datetime) -> str:
    if replacing:
        kept = len(placement.hold)
        # Free, or its job was told to leave. Else it is kept for the time when its job ends, which may take long.
        soon = placement.starts_by is not None and placement.starts_by <= now + CLEARING
        if need.machines == 1:
            if not kept:
                return "Waiting for another machine."
            return "Another machine gets ready for it." if soon else "Waiting for another machine's job to end."
        if kept == need.machines and not soon:
            ready = f"{placement.ready} of them {'is' if placement.ready == 1 else 'are'} free now"
            return f"Waiting for {need.machines} other machines: {ready}, and the jobs on the rest must end first."
        if kept < need.machines:
            so_far = f" Krater keeps {kept} for it so far." if kept else ""
            return f"Waiting for {need.machines} other machines.{so_far}"
        return f"{need.machines} other machines get ready for it."
    if not placement.hold:
        return (
            f"Waiting: {placement.possible} machines that fit are switched on and may be used now, and it needs "
            f"{need.machines}."
        )
    return f"Gathering machines: {placement.ready} of {need.machines} are free."


def notify_endings(session: Session, *, now: datetime, window: timedelta) -> None:
    """One notice for the project's channel for each cluster that ended, as for a job (`Scheduler._notify_endings`)."""
    stmt = sa.select(ComputeCluster).where(
        ComputeCluster.ended_at.is_not(None), ComputeCluster.end_notified_at.is_(None)
    )
    for cluster in list(session.scalars(stmt)):
        members = clusters.members_of(session, cluster)
        if any(job.state not in FINISHED_JOB_STATES for job in members):
            continue  # still saving
        cluster.end_notified_at = now
        if now - cluster.ended_at > window or cluster.state_reason == compute_jobs.MEMBER_CANCEL_REASON:
            continue
        audit.record(
            session,
            None,
            compute_jobs.AUDIT_JOB_ENDED,
            project=cluster.project,
            payload={
                "job_id": str(members[0].id),
                "job_name": cluster.name,
                "owner_id": str(cluster.submitter_id),
                "state": cluster.state.value,
                "reason": cluster.state_reason or "",
                "exit_code": members[0].exit_code,
                "spend_cents": sum(job.spend_cents or 0 for job in members),
                "machines": cluster.machines,
                **saved_files.notice(members[0]),
            },
        )
