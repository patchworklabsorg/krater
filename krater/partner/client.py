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
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import PartnerAssignment, PartnerMachine
from krater.partner import loans, notional
from krater.partner.room import Need, Room, could_run, fits_shape, gpus_in_use, no_disk, short_of_disk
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
#: A machine silent for this long is taken for dead when a moved job waits for it to stop (`PartnerClient.stopped`).
#: A site can stay without new connections for longer (25 minutes so far): then the old command may run on unseen while
#: the job runs elsewhere.
GIVEN_UP = timedelta(minutes=15)
#: How long a moved job waits for a machine that was told to stop it and still reports it. The agent kills all of the
#: job, its runner too, 4 minutes after it was told: what is left then can't be killed.
KILLED_WITHIN = timedelta(minutes=15)
#: A site's window must stay open at least this much longer for a new job to start there.
MIN_WINDOW_LEFT = timedelta(minutes=60)

#: How long the agent may take to stop a job that ended. A machine that still reports it after this isn't about to be
#: free: something on it doesn't end, and no cluster waits for it.
STOPS_WITHIN = timedelta(minutes=30)

#: After an admin cleared a machine for clusters, its earlier losses don't count against it for this long, which is
#: past the time they are counted in (`krater.compute.clusters.BENCH_WINDOW`).
BENCH_AGAIN = timedelta(hours=6)

#: What the agent may say about a job: `exited` and `interrupted` end it.
AGENT_PHASES = ("starting", "running", "exited", "interrupted")
#: What Krater itself notes on a job that the agent had and no longer reports (`krater.partner.agent`): it's gone.
LOST = "lost"
#: What Krater notes when the agent gave the job back because its image failed the machine's check.
UNVERIFIED = "unverified"
#: What Krater notes when it gave an assignment to no agent, because the machine's image keys changed after it.
WITHHELD = "withheld"
ENDING_PHASES = ("exited", "interrupted", LOST, UNVERIFIED, WITHHELD)
#: Why a job in an ending phase is gone. An agent says `interrupted` when the partner took the job back, and also when
#: it couldn't start it (no image, or a damaged one).
_ENDED_WHY = {
    "exited": "the job's process ended",
    "interrupted": "the machine gave the job back",
    LOST: "the machine lost the job",
    UNVERIFIED: "the job's image failed verification",
    WITHHELD: "the machine doesn't trust the key of the job's image",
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
            used = gpus_in_use(session, [m.id for m in machines])
            room = Room(session, machines, now=self._clock())
            rate = notional.machine_hour_microusd(session)
            for machine in machines:
                if machine.num_gpus - len(used.get(machine.id, ())) < query.num_gpus:
                    continue
                if not room.fits(machine, query.num_gpus, Need.of(query)):
                    continue
                found.append(_offer(machine, query.num_gpus, rate))
        found.sort(key=lambda offer: offer.interruptible_price)
        return found[: query.limit]

    def _usable(self, session: Session, query: OfferQuery, *, away: bool = False) -> list[PartnerMachine]:
        """The machines that could take a job of this shape now, whatever is on them. `away`: instead those that are
        with staging and could take it once they are back: production may take them back, or they are on their way."""
        now = self._clock()
        rate = notional.machine_hour_microusd(session)
        if query.max_price_microusd is not None and rate > query.max_price_microusd:
            return []
        found = []
        here = (PartnerMachine.available.is_(True), PartnerMachine.lend_kind.is_(None))
        lent = sa.or_(
            PartnerMachine.lend_kind.in_(loans.RECALLABLE),
            sa.and_(PartnerMachine.lend_kind.is_(None), PartnerMachine.loan != loans.HOME),
        )
        for machine in session.scalars(
            sa.select(PartnerMachine)
            .where(
                *((lent,) if away else here),
                PartnerMachine.trusted,
                PartnerMachine.last_seen_at >= now - AGENT_FRESH,
            )
            .order_by(PartnerMachine.site_code, PartnerMachine.machine_key)
        ):
            if query.machine_id is not None and machine.name != query.machine_id:
                continue
            if away and machine.lend_kind is None and not loans.comes_back(machine, now=now):
                continue
            if not fits_shape(machine, query.gpu_names, query.min_gpu_ram_gb, query.min_cuda):
                continue
            if not checks_out(machine, query.image_key, must_verify=query.must_verify):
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
                if not rows and not room.fits(machine, machine.num_gpus, Need.of(query)):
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
            found += [
                ClusterMachine(
                    offer=_offer(machine, machine.num_gpus, rate),
                    site=machine.site_code,
                    labels=(),
                    clearing=True,
                    clusters=frozenset(machine.clusters),
                    images=frozenset(machine.images),
                    lent=True,
                )
                for machine in self._usable(session, query, away=True)
                if machine.num_gpus >= query.num_gpus and machine.cluster_benched_at is None
            ]
            return found

    def recall(self, machine_ids: Iterable[str]) -> None:
        names = set(machine_ids)
        with self._db() as session:
            lent = session.scalars(sa.select(PartnerMachine).where(PartnerMachine.lend_kind.in_(loans.RECALLABLE)))
            ids = [machine.id for machine in lent if machine.name in names]
            loans.recall(session, ids, why="a job on several machines needs it", now=self._clock())

    def recall_for(self, query: OfferQuery, *, skip: set[str], promised: dict[str, int]) -> bool:
        if query.rental_type != "bid" or query.num_gpus < 1:
            return False
        with self._db() as session:
            away = [machine for machine in self._usable(session, query, away=True) if machine.name not in skip]
            # First those that come back anyway, last those that an admin lent.
            order = (None, loans.IDLE, loans.ADMIN)
            for machine in sorted(away, key=lambda each: (order.index(each.lend_kind), each.name)):
                if promised.get(machine.name, 0) + query.num_gpus > machine.num_gpus:
                    continue
                promised[machine.name] = promised.get(machine.name, 0) + query.num_gpus
                loans.recall(session, [machine.id], why="a job waits for a machine", now=self._clock())
                return True
        return False

    def balance_loans(self, *, most: int | None, keep: int | None, lend: bool, held: set[str]) -> None:
        now = self._clock()
        with self._db() as session:
            loans.balance(
                session,
                most=most,
                keep=keep,
                lend=lend,
                held=held,
                fresh_since=now - AGENT_FRESH,
                open_until=lambda machine: self._open_until(self.sites.get(machine.site_code), now, starting=True),
                now=now,
            )

    def without_room(self, query: OfferQuery, *, cluster: bool) -> NoRoom:
        """How many machines have the GPUs free for it, and lack only the disk."""
        if query.rental_type != "bid" or query.num_gpus < 1:
            return NoRoom()
        with self._db() as session:
            machines = [m for m in self._usable(session, query) if not (cluster and m.cluster_benched_at)]
            short = short_of_disk(
                session, machines, num_gpus=query.num_gpus, job=Need.of(query), cluster=cluster, now=self._clock()
            )
            closed = sum(machine.disk is None and machine.disk_free_gb == 0 for machine, _ in short)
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
        taken = gpus_in_use(session, [machine.id]).get(machine.id, set())
        free = [index for index in range(machine.num_gpus) if index not in taken]
        wanted = machine.num_gpus if launch.whole_machine else max(launch.num_gpus, 1)
        if not machine.available or not machine.trusted or machine.lend_kind is not None or len(free) < wanted:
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
                "sif_signed_by": launch.sif_signed_by,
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
            lent = machine.loan not in (None, loans.HOME)
            phase, why = Phase.GONE, "the machine is needed elsewhere" if lent else "the partner needs the machine"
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
            status=NOT_TAKEN_UP if no_disk(assignment) else assignment.agent_phase or NOT_TAKEN_UP,
            status_msg=why,
            machine_id=machine.name,
            ssh_host=None,
            ssh_port=None,
            public_ipaddr=None,
            started_at=assignment.running_at,
            ends_at=loans.ends_at(machine, closes),
            leave=machine.lend_kind is not None,
            fetching=phase is Phase.PROVISIONING and assignment.agent_phase == "starting",
            unverified=assignment.agent_phase == UNVERIFIED,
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

    def stopped(self, instance_id: str) -> bool:
        """An ended job may run on for minutes, until its machine hears of it and its processes are down. A machine that
        has been silent for `GIVEN_UP` is taken for dead: a job must not wait for it for good. Nor for a process that
        can't be killed, as a crashed GPU driver can leave (`KILLED_WITHIN`)."""
        key = _uuid(instance_id)
        with self._db() as session:
            assignment = session.get(PartnerAssignment, key) if key is not None else None
            if assignment is None or assignment.released_at is not None:
                return True
            now = self._clock()
            if assignment.stop_told_at is not None and now - assignment.stop_told_at >= KILLED_WITHIN:
                return True
            return now - assignment.machine.last_seen_at >= GIVEN_UP

    def has_image(self, machine_id: str, sha256: str) -> bool:
        site_code, _, machine_key = machine_id.partition("/")
        with self._db() as session:
            images = session.scalar(
                sa.select(PartnerMachine.images).where(
                    PartnerMachine.site_code == site_code, PartnerMachine.machine_key == machine_key
                )
            )
            return sha256 in (images or ())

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
def checks_out(machine: PartnerMachine, image_key: str | None, *, must_verify: bool) -> bool:
    """Whether `machine` would run a SIF that `image_key` signed: one that checks signatures refuses a SIF of a
    key it doesn't trust, and with `must_verify` one that checks none gets no job (docs/compute/images.md "Signing")."""
    if machine.image_keys:
        return image_key in machine.image_keys
    return not must_verify


__all__ = [
    "AGENT_FRESH",
    "AGENT_PHASES",
    "AGENT_SILENT",
    "MIN_WINDOW_LEFT",
    "PartnerClient",
    "PartnerError",
    "PartnerRequestFailedError",
    "PartnerUnavailableError",
    "could_run",
    "database",
]
