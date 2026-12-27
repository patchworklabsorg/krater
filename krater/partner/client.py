"""`PartnerClient`: partner compute behind the provider seam (`krater.providers.ComputeProvider`).

Nothing here calls out. The agents on the partner's machines ask Krater for work (`krater.partner.agent`) and say how
it goes; this client reads and writes the same tables (`partner_machines`, `partner_assignments`), so its "API" is the
database. A database error is `PartnerUnavailableError`, as a cloud's timeout would be.

- **Offers** are machines whose agent reported in the last `AGENT_FRESH`, that have a token of their own (or may still
  use their site's: `krater.partner.machine_tokens`), that the partner lets Krater use, with enough free GPUs, at a
  site whose window is open for at least `MIN_WINDOW_LEFT` more. Each has the one fixed price of a machine, however
  many GPUs the job uses (`krater.partner.notional`), for interruptible rentals only. A machine runs several jobs when
  it has the GPUs: each gets its own (`gpu_indexes`).
- **Creating** an instance writes an assignment; the agent picks it up on its next poll.
- **An instance's phase** comes from the agent: provisioning until it runs the job, then running. It is gone when the
  agent stops reporting, the partner takes the machine back, an admin cancels the machine's token, the job's process
  ended, or the site's window has closed.
  While it runs, `Instance.ends_at` says when the window closes, so the scheduler saves the job's checkpoints and ends
  it in time.
- **Destroying** ends the assignment at once; the agent stops the job on its next poll. Its GPUs stay held until the
  agent no longer reports the job (`released_at`), also when it said `exited` or the partner took the machine back,
  so a new job never shares a GPU with one still stopping.
- **Members** see only fixed text about a job's machine: what the agent says (`agent_detail`) is free text that may
  name the partner's hosts or paths, so it stays on the assignment and in the log.

Log lines name the site by its code only (`PTN-1234`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeJob, PartnerAssignment, PartnerMachine
from krater.partner import notional
from krater.partner.sites import BusyTimes, Site, Sites
from krater.providers import Launch, Phase
from krater.providers.errors import ProviderError, ProviderRequestFailedError, ProviderUnavailableError
from krater.providers.money import microusd_to_usd
from krater.providers.types import (
    NOT_TAKEN_UP,
    Charge,
    ClusterMachine,
    Instance,
    NoRoom,
    Offer,
    OfferQuery,
    SearchQuota,
)

logger = logging.getLogger(__name__)

#: A machine whose agent hasn't reported for this long gets no new work.
AGENT_FRESH = timedelta(minutes=2)
#: A running job whose machine's agent hasn't reported for this long is gone: the job moves.
AGENT_SILENT = timedelta(minutes=5)
#: A site's window must stay open at least this much longer for a new job to start there.
MIN_WINDOW_LEFT = timedelta(minutes=60)

#: How long the agent may take to stop a job that ended. A machine that still reports it after this isn't about to be
#: free: something on it doesn't end, and no cluster waits for it.
STOPS_WITHIN = timedelta(minutes=30)

#: After an admin cleared a machine for clusters, its earlier losses don't count against it for this long, which is
#: past the time they are counted in (`krater.compute.clusters.BENCH_WINDOW`).
BENCH_AGAIN = timedelta(hours=6)

TITLE = "Partner compute"

#: The room (GB) that the agent keeps for an image on each free GPU (`biggestImage` in runner/agent.go).
IMAGE_ROOM_GB = 30
#: What the agent says when it gives back a job that its disk has no room for (runner/agentjob.go, runner/images.go).
NO_DISK = ("the machine's disk is almost full", "no room on the disk for the image")
#: How long a machine that said so gets no job that needs as much disk. Else it could get the same one every minute.
NO_DISK_FOR = timedelta(minutes=10)

#: What the agent may say about a job: `exited` and `interrupted` end it.
AGENT_PHASES = ("starting", "running", "exited", "interrupted")
#: What Krater itself notes on a job that the agent had and no longer reports (`krater.partner.agent`): it's gone.
LOST = "lost"
ENDING_PHASES = ("exited", "interrupted", LOST)
#: Why a job in an ending phase is gone. An agent says `interrupted` when the partner took the job back, and also when
#: it couldn't start it (no image, or a damaged one).
_ENDED_WHY = {
    "exited": "the job's process ended",
    "interrupted": "the machine gave the job back",
    LOST: "the machine lost the job",
}


class PartnerError(ProviderError):
    """Base class for every error raised by `krater.partner`."""


class PartnerUnavailableError(PartnerError, ProviderUnavailableError):
    """Krater's own database didn't answer. Safe to retry later."""


class PartnerRequestFailedError(PartnerError, ProviderRequestFailedError):
    def __init__(self, message: str, *, status_code: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error

    @property
    def unavailable(self) -> bool:
        return self.error == "taken"


SessionScope = Callable[[], AbstractContextManager[Session]]


@contextmanager
def database() -> Iterator[Session]:
    """A session of the client's own, committed when the block ends."""
    from krater.db import get_sessionmaker

    session = get_sessionmaker()()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def _uuid(instance_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(instance_id)
    except (ValueError, TypeError, AttributeError):
        return None


class PartnerClient:
    """Partner compute for one worker pass. `sites` is the private sites file's content; `busy` keeps each site's
    busy times between passes."""

    search_quota: SearchQuota | None = None

    def __init__(
        self,
        sites: Sites,
        *,
        sessions: SessionScope = database,
        busy: BusyTimes | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.sites = sites
        self._sessions = sessions
        self.busy = busy or BusyTimes()
        self._clock = clock

    @contextmanager
    def _db(self) -> Iterator[Session]:
        try:
            with self._sessions() as session:
                yield session
        except ProviderError:
            raise
        except sa.exc.SQLAlchemyError as exc:
            raise PartnerUnavailableError(f"partner compute: the database failed: {type(exc).__name__}") from None

    # -- Windows ---------------------------------------------------------------------------------------------------

    def _open_until(self, site: Site | None, now: datetime, *, starting: bool) -> datetime | None:
        """When `site`'s window closes, or `None` while it's closed. For a new job (`starting`), a site whose busy
        times Krater couldn't read counts as closed; a job already running carries on by its windows and blackouts."""
        if site is None or site.ended:
            return None
        busy, known = self.busy.get(site, now)
        if starting and not known:
            return None
        return site.open_until(now, busy)

    # -- Offers ----------------------------------------------------------------------------------------------------

    def search_offers(self, query: OfferQuery) -> list[Offer]:
        if query.rental_type != "bid" or query.num_gpus < 1:
            return []  # interruptible only, and no CPU-only machines
        found: list[Offer] = []
        with self._db() as session:
            machines = self._usable(session, query)
            used = _gpus_in_use(session, [m.id for m in machines])
            room = Room(session, machines, now=self._clock())
            rate = notional.machine_hour_microusd(session)
            for machine in machines:
                if machine.num_gpus - len(used.get(machine.id, ())) < query.num_gpus:
                    continue
                if not room.fits(machine, query.num_gpus, query.disk_gb):
                    continue
                found.append(_offer(machine, query.num_gpus, rate))
        found.sort(key=lambda offer: offer.interruptible_price)
        return found[: query.limit]

    def _usable(self, session: Session, query: OfferQuery) -> list[PartnerMachine]:
        """The machines that could take a job of this shape now, whatever is on them."""
        now = self._clock()
        rate = notional.machine_hour_microusd(session)
        if query.max_price_microusd is not None and rate > query.max_price_microusd:
            return []
        found = []
        for machine in session.scalars(
            sa.select(PartnerMachine)
            .where(
                PartnerMachine.available.is_(True),
                PartnerMachine.trusted,
                PartnerMachine.last_seen_at >= now - AGENT_FRESH,
            )
            .order_by(PartnerMachine.site_code, PartnerMachine.machine_key)
        ):
            if query.machine_id is not None and machine.name != query.machine_id:
                continue
            if not _fits(machine, query.gpu_names, query.min_gpu_ram_gb, query.min_cuda):
                continue
            closes = self._open_until(self.sites.get(machine.site_code), now, starting=True)
            if closes is None or closes - now < MIN_WINDOW_LEFT:
                continue
            found.append(machine)
        return found

    def cluster_machines(self, query: OfferQuery) -> list[ClusterMachine]:
        """The machines that could each take one place of a cluster, whole, with what runs on them now."""
        late = self._clock() - STOPS_WITHIN
        with self._db() as session:
            machines = [
                m for m in self._usable(session, query) if m.num_gpus >= query.num_gpus and m.cluster_benched_at is None
            ]
            rate = notional.machine_hour_microusd(session)
            on_it: dict[uuid.UUID, list[PartnerAssignment]] = {}
            for row in session.scalars(
                sa.select(PartnerAssignment).where(
                    PartnerAssignment.machine_id.in_([m.id for m in machines]),
                    PartnerAssignment.released_at.is_(None),
                )
            ):
                on_it.setdefault(row.machine_id, []).append(row)
            room = Room(session, machines, now=self._clock())
            found = []
            for machine in machines:
                rows = on_it.get(machine.id, [])
                if any(row.ended_at is not None and row.ended_at <= late for row in rows):
                    continue

                # A busy machine's free disk says little: the jobs on it give theirs back when they end.
                # A cluster's job gets all its GPUs.
                if not rows and not room.fits(machine, machine.num_gpus, query.disk_gb):
                    continue
                found.append(
                    ClusterMachine(
                        offer=_offer(machine, machine.num_gpus, rate),
                        site=machine.site_code,
                        labels=tuple(sorted(row.label for row in rows if row.ended_at is None)),
                        clearing=any(row.ended_at is not None for row in rows),
                        clusters=frozenset(machine.clusters),
                        images=frozenset(machine.images),
                    )
                )
            return found

    def without_room(self, query: OfferQuery, *, cluster: bool) -> NoRoom:
        """How many machines have the GPUs free for it, and lack only the disk."""
        if query.rental_type != "bid" or query.num_gpus < 1:
            return NoRoom()
        with self._db() as session:
            machines = [m for m in self._usable(session, query) if not (cluster and m.cluster_benched_at)]
            short = short_of_disk(
                session, machines, num_gpus=query.num_gpus, disk_gb=query.disk_gb, cluster=cluster, now=self._clock()
            )
            closed = sum(machine.disk_free_gb == 0 for machine, _ in short)
            return NoRoom(full=len(short) - closed, closed=closed)

    def bench(self, machine_ids: set[str]) -> None:
        """Keep these machines from clusters until an admin clears them, unless one did since their last loss."""
        now = self._clock()
        with self._db() as session:
            for machine in session.scalars(
                sa.select(PartnerMachine).where(PartnerMachine.cluster_benched_at.is_(None))
            ):
                cleared = machine.cluster_cleared_at
                if machine.name in machine_ids and (cleared is None or now - cleared >= BENCH_AGAIN):
                    machine.cluster_benched_at = now
                    logger.warning("krater.partner: %s: a machine gets no more cluster work", machine.site_code)

    # -- Instances -------------------------------------------------------------------------------------------------

    def create_instance(self, offer_id: str, request: Any) -> str:
        return self.create_group([(offer_id, request)])[0]

    def create_group(self, rentals: list[tuple[str, Any]]) -> list[str]:
        """Assign every job or none: one transaction, which locks the machines in one order."""
        given: dict[int, str] = {}
        with self._db() as session:
            for at in sorted(range(len(rentals)), key=lambda i: rentals[i][0]):
                given[at] = self._assign(session, *rentals[at])
        return [given[at] for at in range(len(rentals))]

    def _assign(self, session: Session, offer_id: str, launch: Launch) -> str:
        machine_id = _uuid(offer_id)
        machine = (
            session.scalar(sa.select(PartnerMachine).where(PartnerMachine.id == machine_id).with_for_update())
            if machine_id is not None
            else None
        )
        if machine is None:
            logger.info("krater.partner: no machine %s for %s", offer_id, launch.label)
            # Never the machine's id: members read this in the job's events.
            raise PartnerRequestFailedError("partner compute: the machine is gone", status_code=404)
        if session.scalar(sa.select(PartnerAssignment.id).where(PartnerAssignment.label == launch.label)):
            raise PartnerRequestFailedError(f"partner compute: {launch.label} is already assigned", status_code=409)
        taken = _gpus_in_use(session, [machine.id]).get(machine.id, set())
        free = [index for index in range(machine.num_gpus) if index not in taken]
        wanted = machine.num_gpus if launch.whole_machine else max(launch.num_gpus, 1)
        if not machine.available or not machine.trusted or len(free) < wanted:
            logger.info("krater.partner: %s: no %s free GPUs for %s", machine.site_code, wanted, launch.label)
            # Never the machine's name: members read this in the job's events.
            raise PartnerRequestFailedError(
                f"partner compute: the machine has no {wanted} free GPUs now", status_code=409, error="taken"
            )
        assignment = PartnerAssignment(
            machine_id=machine.id,
            label=launch.label,
            gpu_indexes=free[:wanted],
            disk_gb=launch.disk_gb,
            launch={
                "project": launch.project_id,
                "cluster": launch.cluster_id,
                "image": launch.image,
                "bootstrap": launch.bootstrap,
                "box": launch.box,
                "runner_sha256": launch.runner_sha256,
                "sif_key": launch.sif_key,
                "sif_sha256": launch.sif_sha256,
                "sif_bytes": launch.sif_bytes,
            },
            launch_env=dict(launch.env),
            created_at=self._clock(),
        )
        session.add(assignment)
        session.flush()
        logger.info("krater.partner: %s: assigned %s (GPUs %s)", machine.site_code, launch.label, free[:wanted])
        return str(assignment.id)

    def _shape(self, assignment: PartnerAssignment, now: datetime) -> Instance:
        machine = assignment.machine
        site = self.sites.get(machine.site_code)
        closes = self._open_until(site, now, starting=False)
        # Fixed text only: members read it in the job's events.
        phase, why, silent = Phase.PROVISIONING, None, False
        if now - machine.last_seen_at >= AGENT_SILENT:
            phase, why, silent = Phase.GONE, "the machine stopped reporting", True
        elif not machine.available:
            phase, why = Phase.GONE, "the partner needs the machine"
        elif not machine.trusted:
            phase, why = Phase.GONE, "the machine was taken out of use"
        elif assignment.agent_phase in ENDING_PHASES:
            phase, why = Phase.GONE, _ENDED_WHY[assignment.agent_phase]
        elif closes is None:
            phase, why = Phase.GONE, "the window closed"
        elif assignment.running_at is not None:  # also when the agent says `starting` again
            phase = Phase.RUNNING
        return Instance(
            id=str(assignment.id),
            label=assignment.label,
            phase=phase,
            stopping=False,
            # A full disk says nothing about the job either, so it uses up none of its tries (`MAX_UNSTARTED_ENDS`).
            status=NOT_TAKEN_UP if _no_disk(assignment) else assignment.agent_phase or NOT_TAKEN_UP,
            status_msg=why,
            machine_id=machine.name,
            ssh_host=None,
            ssh_port=None,
            public_ipaddr=None,
            started_at=assignment.running_at,
            ends_at=closes,
            fetching=phase is Phase.PROVISIONING and assignment.agent_phase == "starting",
            silent=silent,
        )

    def show_instance(self, instance_id: str) -> Instance | None:
        key = _uuid(instance_id)
        if key is None:
            return None
        with self._db() as session:
            assignment = session.get(PartnerAssignment, key)
            if assignment is None or assignment.ended_at is not None:
                return None
            return self._shape(assignment, self._clock())

    def list_instances(self, *, label_prefix: str | None = None) -> list[Instance]:
        now = self._clock()
        with self._db() as session:
            stmt = sa.select(PartnerAssignment).where(PartnerAssignment.ended_at.is_(None))
            if label_prefix is not None:
                stmt = stmt.where(PartnerAssignment.label.startswith(label_prefix, autoescape=True))
            return [self._shape(row, now) for row in session.scalars(stmt.order_by(PartnerAssignment.created_at))]

    def destroy_instance(self, instance_id: str) -> bool:
        key = _uuid(instance_id)
        if key is None:
            return False
        with self._db() as session:
            assignment = session.scalar(
                sa.select(PartnerAssignment).where(PartnerAssignment.id == key).with_for_update(of=PartnerAssignment)
            )
            if assignment is None or assignment.ended_at is not None:
                return False
            assignment.ended_at = self._clock()
            assignment.launch_env = None
            if assignment.delivered_at is None:
                assignment.released_at = assignment.ended_at  # no agent ever got it: nothing runs on its GPUs
            logger.info("krater.partner: %s: ended %s", assignment.machine.site_code, assignment.label)
            return True

    def change_bid(self, instance_id: str, price: Decimal) -> None:
        raise PartnerRequestFailedError("partner compute takes no bids", status_code=400)

    def stop_instance(self, instance_id: str) -> None:
        raise PartnerRequestFailedError("partner compute can't stop a machine and keep its disk", status_code=400)

    def start_instance(self, instance_id: str) -> None:
        raise PartnerRequestFailedError("partner compute can't stop a machine and keep its disk", status_code=400)

    def charges(self, since: datetime, until: datetime) -> list[Charge]:
        return []  # nothing is billed: Krater's notional record is the spend

    def list_ssh_keys(self) -> list[dict[str, Any]]:
        return []

    def account_credit(self) -> Decimal | None:
        return None


def _offer(machine: PartnerMachine, num_gpus: int, rate: int) -> Offer:
    price = microusd_to_usd(rate)
    return Offer(
        id=str(machine.id),
        machine_id=machine.name,
        gpu_name=machine.gpu_name,
        num_gpus=num_gpus,
        gpu_ram_mb=machine.gpu_ram_mb,
        on_demand_price=price,
        interruptible_price=price,
        disk_price_gb_month=Decimal(0),
        transfer_in_microusd_per_gb=0,
        transfer_out_microusd_per_gb=0,
        reliability=None,
        perf=None,
    )


def _gpus_in_use(session: Session, machine_ids: list[uuid.UUID]) -> dict[uuid.UUID, set[int]]:
    """The GPU indexes assignments hold, by machine: live ones, and ended ones the agent may still be stopping (until
    its poll no longer reports them; a machine whose agent went quiet gets no offers anyway)."""
    used: dict[uuid.UUID, set[int]] = {}
    if not machine_ids:
        return used
    rows = session.execute(
        sa.select(PartnerAssignment.machine_id, PartnerAssignment.gpu_indexes).where(
            PartnerAssignment.machine_id.in_(machine_ids),
            PartnerAssignment.released_at.is_(None),
        )
    )
    for machine_id, indexes in rows:
        used.setdefault(machine_id, set()).update(indexes or ())
    return used


def usable_disk_gb(machine: PartnerMachine, gpus: int) -> int | None:
    """The disk that a job on `gpus` of the machine's GPUs can have there, by the agent's last report. `None`: it didn't
    say.

    The agent takes room for an image off its free disk for each free GPU, or half of the disk where that is less, since
    each may get a job of its own (`Agent.request` in runner/agent.go). A job on several GPUs has one image, so the room
    for the others is its own. Never more than the agent then accepts: how many GPUs were free isn't in the report, and
    to count all of them only makes the result smaller. 0 stays 0: with that the agent takes no job at all."""
    said = machine.disk_free_gb
    if said is None:
        return None
    others = machine.num_gpus - gpus
    return max(said, min(said + IMAGE_ROOM_GB * (gpus - 1), 2 * said - IMAGE_ROOM_GB * (others + 1)))


class Room:
    """What disk these machines have for one more job now."""

    def __init__(self, session: Session, machines: Sequence[PartnerMachine], *, now: datetime) -> None:
        ids = [machine.id for machine in machines]
        #: The agent's free disk doesn't count yet the jobs that it hasn't picked up.
        self._staging = _disk_staging(session, ids)
        #: The smallest disk that a machine had no room for lately.
        self.refused = _disk_refused(session, ids, now)

    def disk_gb(self, machine: PartnerMachine, gpus: int) -> int | None:
        """The most that a job on `gpus` of its GPUs may ask for. `None`: the machine doesn't say."""
        usable = usable_disk_gb(machine, gpus)
        if usable is not None:
            usable = max(usable - self._staging.get(machine.id, 0), 0)
        if (refused := self.refused.get(machine.id)) is not None:
            usable = refused - 1 if usable is None else min(usable, refused - 1)
        return usable

    def fits(self, machine: PartnerMachine, gpus: int, disk_gb: int) -> bool:
        usable = self.disk_gb(machine, gpus)
        return usable is None or usable >= disk_gb


def short_of_disk(
    session: Session, machines: Sequence[PartnerMachine], *, num_gpus: int, disk_gb: int, cluster: bool, now: datetime
) -> list[tuple[PartnerMachine, int]]:
    """Of these machines, those that have the GPUs free for a job and lack only the disk, with the disk that it could
    have there. A cluster's job needs the whole machine."""
    used, room = _gpus_in_use(session, [m.id for m in machines]), Room(session, machines, now=now)
    short = []
    for machine in machines:
        taken = len(used.get(machine.id, ()))
        wanted = machine.num_gpus if cluster else num_gpus
        if machine.num_gpus < num_gpus or machine.num_gpus - taken < wanted:
            continue
        if not room.fits(machine, wanted, disk_gb):
            short.append((machine, room.disk_gb(machine, wanted) or 0))
    return short


def _no_disk(assignment: PartnerAssignment) -> bool:
    """Whether the machine gave the job back before it ran because its disk has no room for it."""
    return (
        assignment.agent_phase == "interrupted" and assignment.running_at is None and assignment.agent_detail in NO_DISK
    )


def _disk_refused(session: Session, machine_ids: list[uuid.UUID], now: datetime) -> dict[uuid.UUID, int]:
    """The smallest disk that each machine had no room for lately."""
    rows = session.execute(
        sa.select(PartnerAssignment.machine_id, sa.func.min(PartnerAssignment.disk_gb))
        .where(
            PartnerAssignment.machine_id.in_(machine_ids),
            PartnerAssignment.agent_phase == "interrupted",
            PartnerAssignment.running_at.is_(None),
            PartnerAssignment.agent_detail.in_(NO_DISK),
            PartnerAssignment.agent_seen_at > now - NO_DISK_FOR,
        )
        .group_by(PartnerAssignment.machine_id)
    )
    return dict(rows.all())


def _disk_staging(session: Session, machine_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """The disk of live assignments the agent hasn't reported yet, by machine: its free disk doesn't count them."""
    if not machine_ids:
        return {}
    return dict(
        session.execute(
            sa.select(PartnerAssignment.machine_id, sa.func.sum(PartnerAssignment.disk_gb))
            .where(
                PartnerAssignment.machine_id.in_(machine_ids),
                PartnerAssignment.ended_at.is_(None),
                PartnerAssignment.agent_seen_at.is_(None),
            )
            .group_by(PartnerAssignment.machine_id)
        ).all()
    )


def _fits(
    machine: PartnerMachine, gpu_names: Sequence[str], min_gpu_ram_gb: int | None, min_cuda: float | None
) -> bool:
    if gpu_names and machine.gpu_name not in gpu_names:
        return False
    if min_gpu_ram_gb is not None and (machine.gpu_ram_mb or 0) < min_gpu_ram_gb * 1000:
        return False
    return min_cuda is None or _cuda_at_least(machine.cuda, min_cuda)


def could_run(machine: PartnerMachine, job: ComputeJob) -> bool:
    """Whether `machine` is one that `job` asks for, whatever is on it now."""
    cuda = float(job.min_cuda_major) if job.min_cuda_major and job.num_gpus > 0 else None
    return machine.num_gpus >= job.num_gpus and _fits(machine, job.gpu_names, job.min_gpu_ram_gb, cuda)


def _cuda_at_least(reported: str | None, wanted: float) -> bool:
    """Whether the machine's CUDA (`"12.4"`) is at least `wanted`. An unknown version passes: the job's image check
    already names what it needs, and refusing every machine whose agent doesn't say would leave the site idle."""
    if not reported:
        return True
    try:
        major, _, minor = reported.partition(".")
        return (int(major), int(minor or 0)) >= (int(wanted), round((wanted - int(wanted)) * 10))
    except ValueError:
        return True


__all__ = [
    "AGENT_FRESH",
    "AGENT_PHASES",
    "AGENT_SILENT",
    "MIN_WINDOW_LEFT",
    "TITLE",
    "PartnerClient",
    "PartnerError",
    "PartnerRequestFailedError",
    "PartnerUnavailableError",
    "Room",
    "database",
    "short_of_disk",
    "usable_disk_gb",
]
