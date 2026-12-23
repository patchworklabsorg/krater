"""`PartnerClient`: partner compute behind the provider seam (`krater.providers.ComputeProvider`).

Nothing here calls out. The agents on the partner's machines ask Krater for work (`krater.partner.agent`) and say how
it goes; this client reads and writes the same tables (`partner_machines`, `partner_assignments`), so its "API" is the
database. A database error is `PartnerUnavailableError`, as a cloud's timeout would be.

- **Offers** are machines whose agent reported in the last `AGENT_FRESH`, that the partner lets Krater use, that would
  run the job's SIF (`checks_out`), with enough free GPUs, at a site whose window is open for at least
  `MIN_WINDOW_LEFT` more. Each is priced at the notional rate of its GPU model times the GPUs asked for
  (`krater.partner.notional`), for interruptible rentals only. A machine runs several jobs when it has the GPUs: each
  gets its own (`gpu_indexes`).
- **Creating** an instance writes an assignment; the agent picks it up on its next poll.
- **An instance's phase** comes from the agent: provisioning until it runs the job, then running. It is gone when the
  agent stops reporting, the partner takes the machine back, the job's process ended, or the site's window has closed.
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
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import PartnerAssignment, PartnerMachine
from krater.partner import notional
from krater.partner.sites import BusyTimes, Site, Sites
from krater.providers import Launch, Phase
from krater.providers.errors import ProviderError, ProviderRequestFailedError, ProviderUnavailableError
from krater.providers.money import microusd_to_usd
from krater.providers.types import NOT_TAKEN_UP, Charge, Instance, Offer, OfferQuery, SearchQuota

logger = logging.getLogger(__name__)

#: A machine whose agent hasn't reported for this long gets no new work.
AGENT_FRESH = timedelta(minutes=2)
#: A running job whose machine's agent hasn't reported for this long is gone: the job moves.
AGENT_SILENT = timedelta(minutes=5)
#: A site's window must stay open at least this much longer for a new job to start there.
MIN_WINDOW_LEFT = timedelta(minutes=60)

TITLE = "Partner compute"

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
        now = self._clock()
        found: list[Offer] = []
        with self._db() as session:
            machines = session.scalars(
                sa.select(PartnerMachine)
                .where(PartnerMachine.available.is_(True), PartnerMachine.last_seen_at >= now - AGENT_FRESH)
                .order_by(PartnerMachine.site_code, PartnerMachine.machine_key)
            ).all()
            used = _gpus_in_use(session, [m.id for m in machines])
            staging = _disk_staging(session, [m.id for m in machines])
            rates: dict[str, int | None] = {}
            for machine in machines:
                if query.machine_id is not None and machine.name != query.machine_id:
                    continue
                if machine.num_gpus - len(used.get(machine.id, ())) < query.num_gpus:
                    continue
                if query.gpu_names and machine.gpu_name not in query.gpu_names:
                    continue
                if query.min_gpu_ram_gb is not None and (machine.gpu_ram_mb or 0) < query.min_gpu_ram_gb * 1000:
                    continue
                if query.min_cuda is not None and not _cuda_at_least(machine.cuda, query.min_cuda):
                    continue
                # The agent's free disk doesn't count yet the jobs it hasn't picked up.
                free_disk = (machine.disk_free_gb or 0) - staging.get(machine.id, 0)
                if machine.disk_free_gb is not None and free_disk < query.disk_gb:
                    continue
                if not checks_out(machine, query.image_key, must_verify=query.must_verify):
                    continue
                closes = self._open_until(self.sites.get(machine.site_code), now, starting=True)
                if closes is None or closes - now < MIN_WINDOW_LEFT:
                    continue
                if machine.gpu_name not in rates:
                    rates[machine.gpu_name] = notional.rate_microusd(session, machine.gpu_name, now)
                    if rates[machine.gpu_name] is None:
                        logger.warning(
                            "krater.partner: %s: no price history for %s; its machines get no work",
                            machine.site_code,
                            machine.gpu_name,
                        )
                rate = rates[machine.gpu_name]
                if rate is None:
                    continue
                total = rate * query.num_gpus
                if query.max_price_microusd is not None and total > query.max_price_microusd:
                    continue
                price = microusd_to_usd(total)
                found.append(
                    Offer(
                        id=str(machine.id),
                        machine_id=machine.name,
                        gpu_name=machine.gpu_name,
                        num_gpus=query.num_gpus,
                        gpu_ram_mb=machine.gpu_ram_mb,
                        on_demand_price=price,
                        interruptible_price=price,
                        disk_price_gb_month=Decimal(0),
                        transfer_in_microusd_per_gb=0,
                        transfer_out_microusd_per_gb=0,
                        reliability=None,
                        perf=None,
                    )
                )
        found.sort(key=lambda offer: offer.interruptible_price)
        return found[: query.limit]

    # -- Instances -------------------------------------------------------------------------------------------------

    def create_instance(self, offer_id: str, request: Any) -> str:
        launch: Launch = request
        machine_id = _uuid(offer_id)
        now = self._clock()
        with self._db() as session:
            machine = (
                session.scalar(sa.select(PartnerMachine).where(PartnerMachine.id == machine_id).with_for_update())
                if machine_id is not None
                else None
            )
            if machine is None:
                raise PartnerRequestFailedError(f"partner compute: no machine {offer_id}", status_code=404)
            if session.scalar(sa.select(PartnerAssignment.id).where(PartnerAssignment.label == launch.label)):
                raise PartnerRequestFailedError(f"partner compute: {launch.label} is already assigned", status_code=409)
            taken = _gpus_in_use(session, [machine.id]).get(machine.id, set())
            free = [index for index in range(machine.num_gpus) if index not in taken]
            wanted = max(launch.num_gpus, 1)
            if not machine.available or len(free) < wanted:
                raise PartnerRequestFailedError(
                    f"partner compute: {machine.name} has no {wanted} free GPUs now", status_code=409, error="taken"
                )
            assignment = PartnerAssignment(
                machine_id=machine.id,
                label=launch.label,
                gpu_indexes=free[:wanted],
                disk_gb=launch.disk_gb,
                launch={
                    "project": launch.project_id,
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
                created_at=now,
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
        phase, why = Phase.PROVISIONING, None
        if now - machine.last_seen_at >= AGENT_SILENT:
            phase, why = Phase.GONE, "the machine stopped reporting"
        elif not machine.available:
            phase, why = Phase.GONE, "the partner needs the machine"
        elif assignment.agent_phase in ENDING_PHASES:
            phase, why = Phase.GONE, _ENDED_WHY[assignment.agent_phase]
        elif closes is None:
            phase, why = Phase.GONE, "the window closed"
        elif assignment.running_at is not None:  # also when the agent says `starting` again
            phase = Phase.RUNNING
        # Nothing was downloaded for a withheld one, so it says nothing about the job (`Scheduler._never_starts`).
        begun = assignment.agent_phase if assignment.agent_phase != WITHHELD else None
        return Instance(
            id=str(assignment.id),
            label=assignment.label,
            phase=phase,
            stopping=False,
            status=begun or NOT_TAKEN_UP,
            status_msg=why,
            machine_id=machine.name,
            ssh_host=None,
            ssh_port=None,
            public_ipaddr=None,
            started_at=assignment.running_at,
            ends_at=closes,
            fetching=phase is Phase.PROVISIONING and assignment.agent_phase == "starting",
            unverified=assignment.agent_phase == UNVERIFIED,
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


def checks_out(machine: PartnerMachine, image_key: str | None, *, must_verify: bool) -> bool:
    """Whether `machine` would run a SIF that `image_key` signed: one that checks signatures refuses a SIF of a
    key it doesn't trust, and with `must_verify` one that checks none gets no job (docs/compute/images.md "Signing")."""
    if machine.image_keys:
        return image_key in machine.image_keys
    return not must_verify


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
    "database",
]
