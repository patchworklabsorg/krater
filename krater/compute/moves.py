"""Moving a running job to another machine because a person asked (docs/compute/scheduler.md, "Moving a job by hand").

`krater.services.job_moves` takes the request and writes a `ComputeMove`; the scheduler's passes do the rest, one step
at a time, each saved before the next:

- **waiting**: Krater looks for a machine that the job could start on now, with every check of a new start.
- **holding**: that machine is kept for the job (`Scheduler.moving_to`), and gets the job's image in advance.
- **saving**: the job's runner was asked to upload its checkpoints. The job runs on.
- **switching**: the upload is confirmed, so the old machine is ended. The job starts on the new one once the old one
  says that it has stopped.

Until `switching` the job has lost nothing, so whatever goes wrong ends the move and leaves the job where it is. From
then on it is a queued job, first in line, that resumes from its checkpoints; a lost new machine only makes it wait.
It never has two machines at once.

A move does nothing that the rows don't say, so a worker that stops between two steps goes on from them. The scheduler
calls in here from a few places and knows nothing else of moves.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session

from krater.compute import sif
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeMove,
)
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.compute_move import (
    MOVE_CALLED_OFF,
    MOVE_DONE,
    MOVE_HOLDING,
    MOVE_SAVING,
    MOVE_SWITCHING,
    MOVE_WAITING,
)
from krater.providers.types import Offer

if TYPE_CHECKING:
    from krater.compute.offers import Choice
    from krater.compute.scheduler import Scheduler

logger = logging.getLogger(__name__)

#: `destroy_reason` of the machine that the job left, and how the `stop_reason` of a save for a move begins.
MOVED = "moved to another machine"
#: How long the runner has to confirm its upload. A site can lose its new connections for up to 25 minutes, and waiting
#: that out would keep two machines for one job: the move is called off then, and can be asked for again.
SAVE_WITHIN = timedelta(minutes=20)
#: How long the new machine may take for the image before the move goes on without it: the job then waits for it there.
IMAGE_WITHIN = timedelta(minutes=10)
#: How long a job that left its machine keeps the new one while something else than a machine keeps it from starting.
START_WITHIN = timedelta(minutes=30)
#: How long the job isn't started again on the machine it left.
STAY_AWAY = timedelta(hours=6)
#: What the runner says while it uploads the results of a command that has ended.
_ENDING_PHASE = "saving"

#: How each reason of a job that moves begins.
_WORDS = ("Moving to another machine:", "Moves to another machine when it can:")
LOOKING_WORDS = "Moving to another machine: Krater looks for one. The job runs on meanwhile."
SAVING_WORDS = "Moving to another machine: saving its checkpoints first. The job runs on meanwhile."
HOLDING_WORDS = "Moving to another machine: the new one gets ready. The job runs on meanwhile."
STOPPING_WORDS = "Moving to another machine: its old one stops first."


@dataclass
class Attempt:
    """A start of a moving job, for `Scheduler._start_one`. `dry`: only find out whether it would start, and where."""

    job_id: uuid.UUID
    only: str | None = None  # this machine and no other
    leaving: str | None = None  # the machine that it still runs on
    dry: bool = False
    looked: bool = False  # nothing but a machine was missing
    machine: str | None = None


def of_job(session: Session, job_id: uuid.UUID) -> ComputeMove | None:
    """The job's move that isn't over."""
    return session.scalar(sa.select(ComputeMove).where(ComputeMove.job_id == job_id, ComputeMove.ended_at.is_(None)))


def has_open(job_id=ComputeJob.id) -> sa.ColumnElement[bool]:
    return sa.exists().where(ComputeMove.job_id == job_id, ComputeMove.ended_at.is_(None))


def asked(row: ComputeInstance) -> bool:
    """Whether `row`'s runner saves now because of a move, and not because its machine stops for another reason."""
    return row.stop_requested_at is not None and (row.stop_reason or "").startswith(MOVED)


def wants_save(session: Session, row: ComputeInstance, *, now: datetime) -> bool:
    """Whether the answer to a heartbeat asks for the save (`runner_api.heartbeat`), and notes when it first did. The
    runner sends no heartbeat during a save, so one that it began for an earlier move is over by now, and the next that
    it confirms is of this one."""
    move = of_job(session, row.job_id)
    if move is None or move.state != MOVE_SAVING or _saved(move):
        return False
    move.save_told_at = move.save_told_at or now
    return True


def saving_too(row: ComputeInstance, *, now: datetime) -> bool:
    """Whether the runner may be silent because it saves for a move: it sends no heartbeat meanwhile. A little longer
    than the save may take, since a pass looks at the runner before it calls the move off."""
    return asked(row) and now - row.stop_requested_at < SAVE_WITHIN + timedelta(minutes=5)


def places_kept(session: Session, job: ComputeJob) -> int:
    """How many other jobs of the project are between two machines: they still count against its machines at once."""
    stmt = (
        sa.select(sa.func.count())
        .select_from(ComputeMove)
        .join(ComputeJob, ComputeJob.id == ComputeMove.job_id)
        .where(
            ComputeMove.ended_at.is_(None),
            ComputeMove.state == MOVE_SWITCHING,
            ComputeJob.state == ComputeJobState.QUEUED,
            ComputeJob.project_id == job.project_id,
            ComputeJob.id != job.id,
        )
    )
    return session.scalar(stmt)


def coming_to(session: Session, machine: str) -> list[ComputeJob]:
    """The jobs that `machine` is held for."""
    stmt = (
        sa.select(ComputeJob)
        .join(ComputeMove, ComputeMove.job_id == ComputeJob.id)
        .where(ComputeMove.ended_at.is_(None), ComputeMove.target_machine == machine)
        .order_by(ComputeMove.requested_at)
    )
    return list(session.scalars(stmt))


# -- What the scheduler asks when it starts a job ----------------------------------------------------------------------


def allowed(sched: Scheduler, job: ComputeJob, found: list[Offer]) -> list[Offer]:
    """`found` without the machines held for other jobs' moves and the ones that `job` was moved away from."""
    attempt = sched.attempt
    away = {machine for machine, holder in sched.moving_to.items() if holder != job.id}
    if attempt is None or attempt.only is None:
        # An admin who names the machine may send it back.
        away |= _left(sched.session, job, now=sched.now)
    if attempt is not None:
        attempt.looked = True
        away.add(attempt.leaving)
        if attempt.only is not None:
            found = [offer for offer in found if offer.machine_id == attempt.only]
    return [offer for offer in found if offer.machine_id not in away]


def only_tried(sched: Scheduler, choice: Choice) -> bool:
    """Whether this start was only to find out if it would work: then nothing is rented."""
    if sched.attempt is None or not sched.attempt.dry:
        return False
    sched.attempt.machine = choice.offer.machine_id
    return True


def _left(session: Session, job: ComputeJob, *, now: datetime) -> set[str]:
    stmt = (
        sa.select(ComputeInstance.provider_machine_id)
        .join(ComputeMove, ComputeMove.from_instance_id == ComputeInstance.id)
        .where(
            ComputeMove.job_id == job.id,
            ComputeMove.left_at > now - STAY_AWAY,
            ComputeInstance.provider_machine_id.is_not(None),
        )
    )
    return set(session.scalars(stmt))


# -- The steps ---------------------------------------------------------------------------------------------------------


def go_on(sched: Scheduler) -> None:
    """Before any queued job starts: keep the machines that are held, and take each move as far as it can go."""
    moves = _open(sched)
    # All of them first: a move that fails below must not cost the others their machines.
    sched.moving_to = {move.target_machine: move.job_id for move in moves if move.target_machine is not None}
    if sched.only_clusters:
        return
    for move in moves:
        if move.state != MOVE_WAITING or not _runs(move):
            _guarded(sched, move, _step)


def find_machines(sched: Scheduler, *, by_admin: bool) -> None:
    """Look for a machine for each move that has none. The moves that an admin asked for get theirs before the queued
    jobs and the clusters, also in a pass that starts only clusters; the others after them."""
    if (sched.only_clusters and not by_admin) or _cannot_start(sched):
        return
    for move in _open(sched):
        if move.state == MOVE_WAITING and move.by_admin is by_admin:
            _guarded(sched, move, _find)


def _open(sched: Scheduler) -> list[ComputeMove]:
    stmt = (
        sa.select(ComputeMove)
        .join(ComputeJob, ComputeJob.id == ComputeMove.job_id)
        .where(ComputeMove.ended_at.is_(None), ComputeJob.provider == sched.provider.name)
        .order_by(ComputeMove.requested_at, ComputeMove.id)
    )
    return list(sched.session.scalars(stmt))


def _guarded(sched: Scheduler, move: ComputeMove, step) -> None:
    move_id, job_id = move.id, move.job_id
    try:
        step(sched, move)
        sched.session.commit()
    except Exception as exc:
        sched.session.rollback()
        logger.exception("krater.compute: move %s failed", move_id)
        sched._note_error(f"moving job {job_id}", exc)


def _runs(move: ComputeMove) -> bool:
    row = move.from_instance
    return move.job.state is ComputeJobState.RUNNING and row.is_live and row.destroy_requested_at is None


def _cannot_start(sched: Scheduler) -> bool:
    return sched.halt is not None or sched.runner_sha256 is None or not sched.listed or sched._credit_out()


def _lock(sched: Scheduler, move: ComputeMove) -> bool:
    """Lock the job and read all again. False when the move was stopped since (`job_moves.stop` takes the same lock)."""
    sched.session.flush()
    sched.session.refresh(move.job, with_for_update=True)
    sched.session.refresh(move)
    sched.session.refresh(move.from_instance)
    return move.ended_at is None


def _step(sched: Scheduler, move: ComputeMove) -> None:
    if not _lock(sched, move):
        return
    job, row = move.job, move.from_instance
    if job.state in FINISHED_JOB_STATES:
        call_off(sched.session, move, f"the job is {job.state.value}", now=sched.now, tell=False)
        return
    if move.state != MOVE_SWITCHING and not _runs(move):
        if row.is_live and row.destroy_requested_at is None:
            call_off(sched.session, move, "its machine isn't running", now=sched.now)
            return
        # The job lost its machine, or the last pass stopped on the way: go on as if the move had ended it.
        move.state, move.left_at = MOVE_SWITCHING, sched.now
        sched.session.commit()
        if not _lock(sched, move):
            return
    if move.state == MOVE_SWITCHING:
        _start(sched, move)
        return
    if move.state == MOVE_SAVING and row.stop_requested_at is None:
        move.state = MOVE_HOLDING  # something else asked for the save, and doesn't need it any more
    elif move.state == MOVE_SAVING and not asked(row):
        return  # its machine is stopping for another reason, such as a halt: the held one gets the job
    late = move.state == MOVE_SAVING and sched.now - move.save_asked_at >= SAVE_WITHIN
    if late and not _saved(move):
        why = f"its checkpoints weren't confirmed saved within {int(SAVE_WITHIN.total_seconds() // 60)} minutes"
        call_off(sched.session, move, why, now=sched.now)
        return
    if _cannot_start(sched):
        return
    if not _keep_machine(sched, move):
        return
    if move.state == MOVE_HOLDING:
        if _has_image(sched, move) or sched.now - move.held_at >= IMAGE_WITHIN:
            _ask_to_save(sched, move)
        else:
            job.state_reason = HOLDING_WORDS
    elif _saved(move) and (row.last_heartbeat or {}).get("phase") != _ENDING_PHASE:
        _leave(sched, move)


def _find(sched: Scheduler, move: ComputeMove) -> None:
    machine, why = _would_start(sched, move, move.chosen_machine)
    if not _lock(sched, move) or not _runs(move):
        return
    if machine is None:
        if move.waits:
            move.job.state_reason = f"Moves to another machine when it can: {why}. The job runs on meanwhile."
        else:
            call_off(sched.session, move, why, now=sched.now)
        return
    _hold(sched, move, machine)
    if _has_image(sched, move):
        _ask_to_save(sched, move)
    else:
        move.job.state_reason = HOLDING_WORDS


def _hold(sched: Scheduler, move: ComputeMove, machine: str) -> None:
    before, move.target_machine = move.target_machine, machine
    move.held_at = sched.now
    if move.state == MOVE_WAITING:
        move.state = MOVE_HOLDING
    if before is not None:
        sched.moving_to.pop(before, None)
    sched.moving_to[machine] = move.job_id
    said = "Another machine is held for the job" if before is None else "The held machine is gone; another one is held"
    _event(sched.session, move, "move_machine_held", f"{said}.", now=sched.now)


def _keep_machine(sched: Scheduler, move: ComputeMove) -> bool:
    """Whether the job could still start on the machine held for it, or else on another, which is then held."""
    machine, why = _would_start(sched, move, move.target_machine)
    if machine is None and move.chosen_machine is None:
        machine, why = _would_start(sched, move, None)
    if not _lock(sched, move) or not _runs(move):
        return False
    if machine is None:
        if move.waits:
            _forget_save(move, now=sched.now)
            sched.moving_to.pop(move.target_machine, None)
            move.state, move.target_machine, move.held_at = MOVE_WAITING, None, None
            move.job.state_reason = f"Moves to another machine when it can: {why}. The job runs on meanwhile."
        else:
            call_off(sched.session, move, why, now=sched.now)
        return False
    if machine != move.target_machine:
        _hold(sched, move, machine)
    return True


def _would_start(sched: Scheduler, move: ComputeMove, only: str | None) -> tuple[str | None, str]:
    """Which machine the job would start on if it gave up its own now, or why it wouldn't start.

    The scheduler's own code answers, so nothing that keeps a queued job waiting is found out only after the machine is
    gone: the project's status, holds and budget, the team's verification, the image and its scan, the limits. It runs
    on the job as it would be, in a savepoint that is always undone."""
    session, job, row = sched.session, move.job, move.from_instance
    sched._check_stored(job)  # it commits
    image, own = sif.source(job), sif.own(job)
    if own is not None:
        session.refresh(own)
    if own is not None and not own.ready:
        return None, "its image isn't in Krater's storage any more"
    if sched.image_store is not None and image is not None and image.ready and image.id not in sched._stored:
        return None, "its image isn't in Krater's storage now"
    sched.ask_weave(job.project)
    if not _lock(sched, move) or not _runs(move):
        return None, "its machine stopped"
    attempt = Attempt(job.id, only=only, leaving=row.provider_machine_id, dry=True)
    undo = session.begin_nested()
    event.listen(session, "before_commit", _never)
    try:
        job.state, job.made_room_at, job.held_since = ComputeJobState.QUEUED, sched.now, None
        row.state = ComputeInstanceState.DESTROYED
        session.flush()
        sched.attempt = attempt
        sched._start_one(job, set(sched.taken))
        why = job.state_reason or ""
    finally:
        sched.attempt = None
        event.remove(session, "before_commit", _never)
        undo.rollback()
        session.refresh(job)
        session.refresh(row)
    if attempt.machine is not None:
        return attempt.machine, ""
    if attempt.looked and why.startswith("Waiting for a free machine"):
        return None, (
            "the chosen machine isn't free or doesn't fit it"
            if move.chosen_machine is not None
            else "no other machine that fits it is free"
        )
    why = why.removeprefix("Waiting: ").rstrip(".") or "it couldn't start on another machine"
    return None, why[:1].lower() + why[1:]


def _never(session: Session) -> None:
    raise RuntimeError("a start that is only tried must not commit: the job would lose its machine")


def _has_image(sched: Scheduler, move: ComputeMove) -> bool:
    image = sif.for_job(move.job)
    return image is None or sched.client.has_image(move.target_machine, image.sha256)


def _ask_to_save(sched: Scheduler, move: ComputeMove) -> None:
    job, row = move.job, move.from_instance
    move.state, move.save_asked_at, move.save_told_at = MOVE_SAVING, sched.now, None
    row.stop_requested_at, row.stop_reason = sched.now, MOVED
    job.state_reason = SAVING_WORDS
    _event(sched.session, move, "save_requested", "Saving checkpoints before the job moves.", now=sched.now)


def _saved(move: ComputeMove) -> bool:
    synced = move.from_instance.last_synced_at
    return synced is not None and move.save_told_at is not None and synced >= move.save_told_at


def _leave(sched: Scheduler, move: ComputeMove) -> None:
    """Everything is saved and the other machine is there: end this one. From here on the job can't stay."""
    job, row = move.job, move.from_instance
    move.state, move.left_at = MOVE_SWITCHING, sched.now
    row.destroy_requested_at, row.destroy_reason = sched.now, MOVED
    _event(
        sched.session,
        move,
        "moving",
        "Its checkpoints are saved. The job leaves its machine and goes on from them on the other one.",
        now=sched.now,
    )
    # Before the provider is told: a pass that dies after this finds the machine to be ended (`Scheduler._watch_one`).
    sched.session.commit()
    if sched._destroy(row, MOVED):
        sched._requeue_moved(job)
        if job.state is ComputeJobState.QUEUED:
            job.state_reason = STOPPING_WORDS


def _start(sched: Scheduler, move: ComputeMove) -> None:
    """The job has left its machine. Start it on the held one, once nothing of it runs on the old one."""
    job, row = move.job, move.from_instance
    if any(each.is_live and each.attempt > row.attempt for each in job.instances):
        _over(move, "It moved to another machine.", now=sched.now)  # the last pass got this far
        return
    if job.state is not ComputeJobState.QUEUED:
        return  # its machine isn't confirmed gone yet
    if row.provider_instance_id is not None and not sched.client.stopped(row.provider_instance_id):
        job.state_reason = STOPPING_WORDS
        return
    if _cannot_start(sched):
        return  # the queue says why it waits, and the machine stays held
    target = move.target_machine
    for only in [target, None] if target is not None else [None]:
        if only is None and move.chosen_machine is not None and target is not None:
            _event(sched.session, move, "move_machine_gone", "The chosen machine isn't free any more.", now=sched.now)
        attempt = Attempt(job.id, only=only)
        sched._check_stored(job)
        sched.attempt = attempt
        try:
            stop = sched._start_one(job, sched.taken)
        finally:
            sched.attempt = None
        if job.state is ComputeJobState.STARTING:
            _over(move, "It moved to another machine.", now=sched.now)
            _event(sched.session, move, "moved", "The job starts on the other machine.", now=sched.now)
            return
        if job.state is not ComputeJobState.QUEUED:
            call_off(sched.session, move, f"the job is {job.state.value}", now=sched.now, tell=False)
            return
        if stop:
            return  # the provider doesn't answer
        if target is not None and not attempt.looked and sched.now - move.left_at < START_WITHIN:
            return  # something else than a machine is missing, for a moment perhaps: it keeps this one
    # It waits like any job now, but before the others (`made_room_at`). A queued job holds no budget.
    job.hold_cents = 0
    _over(move, "It left its machine and waits for another.", now=sched.now)
    _event(
        sched.session,
        move,
        "move_queued",
        "The job left its machine, but no other one is free now. It is first in line and goes on from its last "
        "checkpoint.",
        now=sched.now,
    )


def _over(move: ComputeMove, outcome: str, *, now: datetime) -> None:
    move.state, move.ended_at, move.outcome, move.target_machine = MOVE_DONE, now, outcome, None


def _forget_save(move: ComputeMove, *, now: datetime) -> None:
    row = move.from_instance
    if asked(row):
        row.stop_requested_at = row.stop_reason = None
        # Its runner may have been silent for all of the save: that is no reason to give the machine up now.
        row.watch_resumed_at = now


def call_off(session: Session, move: ComputeMove, why: str, *, now: datetime, tell: bool = True, **payload) -> None:
    """End the move and leave the job where it is. The caller has locked the job. `why`: as the team reads it."""
    job = move.job
    if move.state != MOVE_SWITCHING:
        _forget_save(move, now=now)
        if (job.state_reason or "").startswith(_WORDS):
            job.state_reason = None
    move.state, move.ended_at, move.target_machine = MOVE_CALLED_OFF, now, None
    move.outcome = f"Not moved: {why}."
    if tell:
        message = f"The move was called off: {why}. The job runs on where it is."
        _event(session, move, "move_called_off", message, now=now, **payload)


def _event(session: Session, move: ComputeMove, kind: str, message: str, *, now: datetime, **payload) -> None:
    session.add(
        ComputeEvent(
            job_id=move.job_id,
            instance_id=move.from_instance_id,
            kind=kind,
            message=message,
            payload={"move_id": str(move.id), **payload},
            at=now,
        )
    )


__all__ = [
    "LOOKING_WORDS",
    "MOVED",
    "SAVE_WITHIN",
    "STAY_AWAY",
    "allowed",
    "asked",
    "call_off",
    "coming_to",
    "find_machines",
    "go_on",
    "has_open",
    "of_job",
    "only_tried",
    "places_kept",
    "saving_too",
    "wants_save",
]
