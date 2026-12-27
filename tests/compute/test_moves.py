"""Moving a running job to another partner machine because a person asked (`krater.compute.moves`): it gives its machine
up only for another that is held for it, and only once its checkpoints are saved."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.compute import moves, runner_api, scheduler, spend
from krater.compute.moves import STAY_AWAY
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeMove,
    DefinitionBuild,
    DefinitionFile,
    PartnerAssignment,
)
from krater.models.compute_move import (
    MOVE_CALLED_OFF,
    MOVE_DONE,
    MOVE_HOLDING,
    MOVE_SAVING,
    MOVE_SWITCHING,
    MOVE_WAITING,
)
from krater.partner.client import GIVEN_UP, KILLED_WITHIN, PartnerClient
from krater.partner.sites import BusyTimes
from krater.services import compute_halt, compute_jobs, compute_settings, job_moves
from krater.services.compute_files import JobFile
from krater.services.errors import ConfirmationRequired, InvalidState, NotAllowed, ValidationFailed
from tests.compute.test_partner_provider import NOW, _instance, _job, _run, partner  # noqa: F401
from tests.partner.support import CODE, Clock, poll
from tests.services.conftest import reviewer  # noqa: F401


class Site:
    """Machines that poll, and runners that beat and save, on a clock that the test moves."""

    def __init__(self, session, partner, names=("m-1", "m-2")) -> None:  # noqa: F811
        self.session, (self.sites, _, _) = session, partner
        self.client = PartnerClient(self.sites, sessions=self._own_session, busy=BusyTimes(), clock=Clock(NOW))
        self.now = NOW
        self.up = list(names)
        self.closed: set[str] = set()  # the partner needs these
        self.silent: set[str] = set()  # these can't reach Krater
        self.running: dict[str, dict[str, dict]] = {name: {} for name in names}
        self.images: dict[str, list[str] | None] = {}
        self.stuck: set[str] = set()  # their jobs don't end when told to
        self.stores = True  # uploads get through
        self.phase = "running"
        self.commands: list[tuple[str, int, str]] = []  # (machine, attempt, "start" or "stop")
        self.answers: dict[str, dict] = {}

    @contextmanager
    def _own_session(self):
        """The client has a session of its own, whose commits end nothing of the scheduler's. Here it is the test's."""
        yield self.session
        self.session.flush() if self.session.in_nested_transaction() else self.session.commit()

    def poll(self, name: str) -> dict:
        reported = [{"id": key, "phase": "running", "detail": None} for key in self.running[name]]
        more = {"images": self.images[name]} if self.images.get(name) is not None else {}
        answer = poll(
            self.session, self.sites, self.now, machine=name, available=name not in self.closed, jobs=reported, **more
        )
        self.answers[name] = answer
        for key in answer["stop"]:
            if key in self.running[name] and name not in self.stuck:
                self._command(name, self.running[name].pop(key), "stop")
        for job in answer["jobs"]:
            if job["id"] not in self.running[name] and "env" in job:
                self.running[name][job["id"]] = job
                self._command(name, job, "start")
                row = runner_api.authenticate(self.session, job["env"]["KRATER_JOB_TOKEN"])
                runner_api.start(self.session, row, now=self.now, settings=get_settings())
                job["token"] = job["env"]["KRATER_JOB_TOKEN"]
        return answer

    def _command(self, name: str, job: dict, what: str) -> None:
        self.commands.append((name, int(job["label"].rsplit("-", 1)[1]), what))

    def beat(self) -> None:
        """What each runner does in a minute: a heartbeat, and a save when the answer asks for one."""
        for name, jobs in self.running.items():
            for job in jobs.values():
                if name in self.silent:
                    continue
                try:
                    row = runner_api.authenticate(self.session, job["token"])
                except NotAllowed:
                    continue
                reply = runner_api.heartbeat(self.session, row, {"phase": self.phase, "gpu_util": 90.0}, now=self.now)
                if reply.sync and self.stores:
                    runner_api.synced(self.session, row, now=self.now)
        self.session.commit()

    def machines(self) -> None:
        for name in self.up:
            if name not in self.silent:
                self.poll(name)
        self.session.commit()

    def krater(self) -> scheduler.PassResult:
        return _run(self.session, self.client, self.now)

    def step(self, times: int = 1, *, of: timedelta = timedelta(seconds=30)) -> None:
        for _ in range(times):
            self.now += of
            self.machines()
            self.beat()
            assert self.krater().errors == 0
            self.check()

    def check(self) -> None:
        """No two machines ever run one job's command."""
        live = [job["label"].rsplit("-", 1)[0] for jobs in self.running.values() for job in jobs.values()]
        assert len(live) == len(set(live)), self.commands


@pytest.fixture
def site(db_session, partner):  # noqa: F811
    return Site(db_session, partner)


def _start(site, member, project, **spec):
    site.machines()
    job = _job(site.session, member, project, **spec)
    site.krater()
    site.step(3)
    assert job.state is ComputeJobState.RUNNING
    return job


def _files(at: datetime) -> list[JobFile]:
    return [JobFile("checkpoints", "last.pt", 10, at)]


def _ask(site, actor, job, **more) -> ComputeMove:
    more.setdefault("files", _files(site.now))
    move = job_moves.move(site.session, actor, job=job, now=site.now, **more)
    site.session.commit()
    return move


def _on(site, job) -> str:
    return _instance(site.session, job).provider_machine_id.partition("/")[2]


def _other(site, job) -> str:
    return "m-2" if _on(site, job) == "m-1" else "m-1"


def _texts(session, job) -> str:
    said = session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.job_id == job.id))
    return "\n".join([*said, job.state_reason or ""])


def _kinds(session, job) -> list[str]:
    stmt = sa.select(ComputeEvent.kind).where(ComputeEvent.job_id == job.id).order_by(ComputeEvent.seq)
    return list(session.scalars(stmt))


def test_a_job_moves_after_its_save_and_only_once_the_old_machine_stopped(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old, first, queued_at = _on(site, job), _instance(db_session, job), job.queued_at
    move = _ask(site, member, job)

    site.krater()
    assert move.state == MOVE_SAVING and move.target_machine == f"{CODE}/{_other(site, job)}"
    assert job.state is ComputeJobState.RUNNING and "saving its checkpoints" in job.state_reason

    hold = job.hold_cents
    site.now += timedelta(seconds=10)
    site.beat()
    site.krater()
    # Saved: it gave up the old machine, which runs its command until its next poll. Nothing else starts till then.
    assert move.state == MOVE_SWITCHING and job.state is ComputeJobState.QUEUED
    assert first.destroy_reason == moves.MOVED and len(job.instances) == 1
    assert job.hold_cents == hold > 0

    site.step(6)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) != old
    assert move.state == MOVE_DONE and move.outcome == "It moved to another machine."
    assert [what for _, _, what in site.commands] == ["start", "stop", "start"]
    assert [attempt for _, attempt, _ in site.commands] == [1, 1, 2]
    assert job.queued_at == queued_at and job.started_at < move.requested_at
    kinds = _kinds(db_session, job)
    order = ["move_requested", "move_machine_held", "save_requested", "synced", "moving", "moved", "running"]
    assert [kind for kind in kinds if kind in order][-7:] == order
    # Members read all of this, and never where a job runs.
    assert CODE not in _texts(db_session, job) and "m-1" not in _texts(db_session, job)


def test_no_free_machine_leaves_the_job_running(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    site.closed.add(_other(site, job))
    site.step()
    move = _ask(site, member, job)
    site.step(2)
    assert move.state == MOVE_CALLED_OFF and "no other machine that fits it is free" in move.outcome
    assert job.state is ComputeJobState.RUNNING and job.state_reason is None
    row = _instance(db_session, job)
    assert row.stop_requested_at is None and "save_requested" not in _kinds(db_session, job)


def test_with_wait_it_moves_once_a_machine_is_free(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    site.closed.add(_other(site, job))
    site.step()
    move = _ask(site, member, job, wait=True)
    site.step(6)
    assert move.state == MOVE_WAITING and job.state is ComputeJobState.RUNNING
    assert "no other machine that fits it is free" in job.state_reason
    site.closed.clear()
    site.step(8)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING and _on(site, job) != old


def test_no_other_job_gets_the_held_machine(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    site.stores = False
    move = _ask(site, member, job)
    site.krater()
    assert move.state == MOVE_SAVING
    # A short job, which may even use a machine that is held for a cluster. It needs both GPUs, so the job's own old
    # machine can't have it either.
    other = _job(db_session, member, project, name="short", num_gpus=2, max_runtime_minutes=5)
    site.step(4)
    assert other.state is ComputeJobState.QUEUED
    site.stores = True
    site.step(8)
    assert move.state == MOVE_DONE and _on(site, job) != _on(site, other)


def test_a_queued_job_goes_before_a_move(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    waiting = _job(db_session, member, project, name="first", num_gpus=2)
    move = _ask(site, member, job)
    site.krater()
    assert waiting.state is ComputeJobState.STARTING and move.state == MOVE_CALLED_OFF
    assert job.state is ComputeJobState.RUNNING


def test_a_save_that_is_never_confirmed_calls_the_move_off(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    site.stores = False
    move = _ask(site, member, job)
    site.step(39)
    assert move.state == MOVE_SAVING
    site.step(3)
    assert move.state == MOVE_CALLED_OFF and "weren't confirmed saved within 20 minutes" in move.outcome
    row = _instance(db_session, job)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == old and row.stop_requested_at is None
    assert "The job runs on where it is" in _texts(db_session, job)
    # Asked again once the storage can be reached: it works.
    site.stores = True
    again = _ask(site, member, job)
    site.step(8)
    assert again.state == MOVE_DONE and _on(site, job) != old


def test_a_late_confirmation_of_an_earlier_save_does_not_count(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    row = _instance(db_session, job)
    _ask(site, member, job)
    site.krater()
    job_moves.stop(db_session, member, job=job, now=site.now)
    move = _ask(site, member, job)
    site.krater()
    assert move.state == MOVE_SAVING
    site.now += timedelta(seconds=5)
    runner_api.synced(db_session, row, now=site.now)  # what the runner began for the first
    site.krater()
    assert move.state == MOVE_SAVING and row.destroy_requested_at is None
    assert runner_api.heartbeat(db_session, row, {"phase": "running"}, now=site.now).sync
    site.step(8)
    assert move.state == MOVE_DONE


def test_a_runner_silent_during_the_save_is_not_given_up(db_session, member, admin, project, site) -> None:
    compute_settings.set_project_overrides(
        db_session,
        admin,
        project=project,
        overrides={"heartbeat_timeout_minutes": 10},
        reason="Test.",
    )
    job = _start(site, member, project)
    move = _ask(site, member, job)
    site.krater()
    beat, site.beat = site.beat, lambda: None  # a runner sends no heartbeat while it uploads
    site.step(38)
    assert move.state == MOVE_SAVING and job.state is ComputeJobState.RUNNING
    site.step(6)
    assert move.state == MOVE_CALLED_OFF and job.state is ComputeJobState.RUNNING
    site.beat = beat
    site.step(4)
    assert job.state is ComputeJobState.RUNNING


@pytest.mark.parametrize("files", [[], None, "old"])
def test_a_move_that_could_lose_work_is_confirmed_first(db_session, member, project, site, files) -> None:
    job = _start(site, member, project)
    site.step(60)
    stored = _files(site.now - timedelta(hours=9)) if files == "old" else files
    with pytest.raises(ConfirmationRequired) as asked:
        _ask(site, member, job, files=stored)
    says = {None: "couldn't look", "old": "last stored checkpoint is 9 hours old"}
    assert (
        says.get(files if files is None or files == "old" else "", "never stored a checkpoint") in asked.value.message
    )
    assert "outputs folder" in asked.value.message
    db_session.rollback()
    assert moves.of_job(db_session, job.id) is None
    assert _ask(site, member, job, files=stored, confirm_loss=True).state == MOVE_WAITING


@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.parametrize("only_clusters", [False, True])
def test_an_admins_move_goes_before_queued_jobs(db_session, member, admin, project, site, wait, only_clusters) -> None:
    job = _start(site, member, project)
    new = _other(site, job)
    if wait:  # it waits for its machine, and gets it before the queued job when it is free again
        site.closed.add(new)
        site.step()
    waiting = _job(db_session, member, project, name="first", num_gpus=2)
    move = _ask(site, admin, job, reason="Needed.", wait=wait)
    if wait:
        site.step(2)
        assert move.state == MOVE_WAITING and waiting.state is ComputeJobState.QUEUED
        site.closed.clear()
        site.now += timedelta(seconds=10)
        site.machines()
    _run(db_session, site.client, site.now, only_clusters=only_clusters)
    assert move.by_admin and move.target_machine == f"{CODE}/{new}" and waiting.state is ComputeJobState.QUEUED
    site.step(6)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING and _on(site, job) == new


def test_the_old_machine_is_free_for_it_again_after_a_while(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    move = _ask(site, member, job)
    site.step(8)
    assert move.state == MOVE_DONE
    left = move.left_at
    site.now = NOW
    for ago, away in [(STAY_AWAY - timedelta(minutes=1), {f"{CODE}/{old}"}), (STAY_AWAY, set())]:
        move.left_at = site.now - ago
        db_session.flush()
        assert moves._left(db_session, job, now=site.now) == away
    assert timedelta(hours=6) == STAY_AWAY and left is not None


def test_it_does_not_go_back_to_the_machine_it_left(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old, new = _on(site, job), _other(site, job)
    _ask(site, member, job)
    site.step(8)
    assert _on(site, job) == new
    site.closed.add(new)  # the partner takes the new one back: only the old one is free
    site.step(6)
    assert job.state is ComputeJobState.QUEUED and job.state_reason.startswith("Waiting for a free machine")
    site.closed.clear()
    site.step(6)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == new != old


def test_the_held_machine_is_taken_back_before_the_job_left(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old, new = _on(site, job), _other(site, job)
    site.stores = False
    move = _ask(site, member, job)
    site.krater()
    site.closed.add(new)
    site.stores = True
    site.step(4)
    assert move.state == MOVE_CALLED_OFF and job.state is ComputeJobState.RUNNING and _on(site, job) == old
    assert _instance(db_session, job).stop_requested_at is None


def test_the_held_machine_is_taken_back_after_the_job_left(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old, new = _on(site, job), _other(site, job)
    move = _ask(site, member, job)
    site.krater()
    site.now += timedelta(seconds=10)
    site.beat()
    site.krater()
    assert move.state == MOVE_SWITCHING
    site.closed.add(new)
    site.step(4)
    assert move.state == MOVE_DONE and "waits for another" in move.outcome
    assert job.state is ComputeJobState.QUEUED and job.hold_cents == 0 and job.made_room_at is not None
    site.closed.clear()
    site.step(5)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == new != old


def test_the_old_machine_is_taken_back_during_the_save(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old, new = _on(site, job), _other(site, job)
    site.stores = False
    move = _ask(site, member, job)
    site.step(2)
    assert move.state == MOVE_SAVING
    site.closed.add(old)
    site.step(6)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING and _on(site, job) == new


def test_the_job_waits_while_its_old_command_runs_on(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    site.stuck.add(old)
    move = _ask(site, member, job)
    site.step(30)
    assert move.state == MOVE_SWITCHING and job.state is ComputeJobState.QUEUED
    assert "its old one stops first" in job.state_reason and move.target_machine is not None
    site.stuck.clear()
    site.step(5)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING


def test_a_dead_old_machine_does_not_keep_the_job_for_good(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    move = _ask(site, member, job)
    site.krater()
    site.now += timedelta(seconds=10)
    site.beat()
    site.krater()
    assert move.state == MOVE_SWITCHING
    site.silent.add(old)
    # The command may still run there, unseen, so `check` doesn't hold after this: nobody can tell.
    site.step(int(GIVEN_UP / timedelta(seconds=30)) - 2)
    assert job.state is ComputeJobState.QUEUED
    site.check = lambda: None
    site.step(5)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) != old


def test_a_new_machine_that_fails_puts_the_job_back_in_the_queue(db_session, member, project, partner) -> None:  # noqa: F811
    site = Site(db_session, partner, names=("m-1", "m-2", "m-3"))
    job = _start(site, member, project, on_max_wait=ComputeEscalation.CANCEL, max_wait_minutes=1)
    site.step(10)  # it is older than its max wait by now
    old = _on(site, job)
    _ask(site, member, job)
    for _ in range(12):
        site.step()
        if job.state is ComputeJobState.STARTING:
            break
    second = _on(site, job)
    site.closed.add(second)  # before its runner starts
    site.step(6)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) not in (old, second) and job.attempts == 3


@pytest.mark.parametrize("when", ["waiting", "saving", "switching"])
def test_a_cancel_ends_the_move_too(db_session, member, project, site, when) -> None:
    job = _start(site, member, project)
    move = _ask(site, member, job)
    if when != "waiting":
        site.krater()
    if when == "switching":
        site.now += timedelta(seconds=10)
        site.beat()
        site.krater()
    assert move.state == when
    compute_jobs.cancel_job(db_session, member, job=job, now=site.now)
    db_session.commit()
    site.step(4)
    assert job.state is ComputeJobState.CANCELLED and move.state == MOVE_CALLED_OFF and move.target_machine is None
    assert not any(row.is_live for row in job.instances) and not any(site.running.values())
    free = _job(db_session, member, project, name="next", num_gpus=2)
    site.step()
    assert free.state is not ComputeJobState.QUEUED


def test_the_job_ends_by_itself_during_the_save(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    site.stores = False
    move = _ask(site, member, job)
    site.step(2)
    runner_api.report_exit(db_session, _instance(db_session, job), 0, now=site.now)
    site.step(3)
    assert job.state is ComputeJobState.SUCCEEDED and move.state == MOVE_CALLED_OFF
    assert "move_called_off" not in _kinds(db_session, job)


def test_a_command_that_has_ended_keeps_its_machine_for_its_results(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    move = _ask(site, member, job)
    site.krater()
    site.phase = "saving"
    site.step(4)
    assert move.state == MOVE_SAVING and _instance(db_session, job).destroy_requested_at is None
    with pytest.raises(InvalidState, match="already moving"):
        _ask(site, member, job)


def test_the_budget_is_reached_during_the_save(db_session, member, project, site, monkeypatch) -> None:
    job = _start(site, member, project)
    site.stores = False
    move = _ask(site, member, job)
    site.step(2)
    monkeypatch.setattr(scheduler.budget, "latest_spend_cents", lambda *_: 10**9)
    site.step(2)
    assert job.state is ComputeJobState.FAILED and "budget" in job.state_reason
    assert move.state == MOVE_CALLED_OFF and not any(row.is_live for row in job.instances)


def test_what_would_keep_a_queued_job_waiting_calls_the_move_off_before_anything_stops(
    db_session, member, project, site, monkeypatch
) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    before = _kinds(db_session, job)
    monkeypatch.setattr(scheduler.Scheduler, "_held_for_verification", lambda *_: "Waiting until the team is verified.")
    move = _ask(site, member, job)
    site.step(2)
    assert move.state == MOVE_CALLED_OFF and "until the team is verified" in move.outcome
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == old
    # The question left nothing behind.
    assert _kinds(db_session, job) == [*before, "move_requested", "move_called_off"]
    assert job.made_room_at is None and job.attempts == 1


def test_a_halt_during_a_move_stops_the_machine_as_any_and_the_job_goes_on_later(
    db_session, member, admin, project, site
) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    move = _ask(site, member, job)
    site.krater()
    compute_halt.pause(db_session, admin, reason="Test.", now=site.now)
    db_session.commit()
    site.step(6)
    assert job.state is ComputeJobState.QUEUED and _instance(db_session, job).destroy_reason == scheduler.HALTED
    compute_halt.resume(db_session, admin, reason="Test over.", now=site.now)
    db_session.commit()
    site.step(5)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING and _on(site, job) != old


@pytest.mark.parametrize("dies_after", ["hold", "ask", "destroy asked", "destroyed", "rent"])
def test_a_worker_that_dies_on_the_way_goes_on(db_session, member, project, site, monkeypatch, dies_after) -> None:
    job = _start(site, member, project)
    old = _on(site, job)

    class Dead(BaseException):
        pass

    def die(*_, **__):
        raise Dead

    target, name = {
        "hold": (moves, "_has_image"),
        "ask": (scheduler.Scheduler, "_name_spares"),
        "destroy asked": (scheduler.Scheduler, "_destroy"),
        "destroyed": (scheduler.Scheduler, "_requeue_moved"),
        "rent": (moves, "_over"),
    }[dies_after]
    move = _ask(site, member, job)
    if dies_after not in ("hold", "ask"):
        site.krater()
    with monkeypatch.context() as patch:
        patch.setattr(target, name, die)
        with pytest.raises(Dead):
            for _ in range(8):
                site.now += timedelta(seconds=20)
                site.machines()
                site.beat()
                site.krater()
    db_session.rollback()
    site.step(8)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING and _on(site, job) != old
    assert [what for _, _, what in site.commands] == ["start", "stop", "start"] and len(job.instances) == 2


def test_both_machines_are_paid_for_as_long_as_each_runs(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    site.step(20, of=timedelta(minutes=1))
    _ask(site, member, job)
    site.step(8)
    site.step(20, of=timedelta(minutes=1))
    spend.accrue(db_session, now=site.now)
    first, second = sorted(job.instances, key=lambda row: row.attempt)
    assert first.state is ComputeInstanceState.DESTROYED and second.state is ComputeInstanceState.RUNNING
    # Neither pays for the time when the job had left one and hadn't started on the other.
    assert first.run_seconds == (first.destroyed_at - first.running_since).total_seconds()
    assert second.run_seconds == (site.now - second.running_since).total_seconds()
    assert second.created_at >= first.destroyed_at


def test_a_moving_job_keeps_its_place_among_the_projects_machines(db_session, member, admin, project, site) -> None:
    compute_settings.set_project_overrides(
        db_session, admin, project=project, overrides={"max_machines": 1}, reason="Test."
    )
    job = _start(site, member, project)
    other = _job(db_session, member, project, name="next")
    move = _ask(site, member, job)
    site.step(8)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING
    assert other.state is ComputeJobState.QUEUED and "1 machines at once" in other.state_reason


def test_the_image_comes_first(db_session, member, project, site, monkeypatch) -> None:
    from krater.compute.sif import Sif

    image = Sif(key="images/x.sif", sha256="a" * 64, bytes=5)
    job = _start(site, member, project)
    new = _other(site, job)
    monkeypatch.setattr(moves.sif, "for_job", lambda _: image)
    site.images = {"m-1": [], "m-2": []}
    move = _ask(site, member, job)
    site.krater()
    assert move.state == MOVE_HOLDING and "the new one gets ready" in job.state_reason
    site.step(2)
    assert [each["sha256"] for each in site.answers[new]["prefetch"]] == [image.sha256]
    assert move.state == MOVE_HOLDING
    site.images[new] = [image.sha256]
    site.step()
    assert move.state == MOVE_SAVING


def test_an_image_that_does_not_come_holds_the_move_up_for_a_while_only(
    db_session, member, project, site, monkeypatch
) -> None:
    from krater.compute.sif import Sif

    job = _start(site, member, project)
    monkeypatch.setattr(moves.sif, "for_job", lambda _: Sif(key="images/x.sif", sha256="a" * 64, bytes=5))
    move = _ask(site, member, job)  # an agent from before images in advance reports none
    site.step(19)
    assert move.state == MOVE_HOLDING
    site.step(12)
    assert move.state == MOVE_DONE


# -- Asking -----------------------------------------------------------------------------------------------------------


def test_a_second_ask_and_a_stop(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    move = _ask(site, member, job)
    with pytest.raises(InvalidState, match="already moving"):
        _ask(site, member, job)
    site.krater()
    job_moves.stop(db_session, member, job=job, now=site.now)
    db_session.commit()
    assert move.state == MOVE_CALLED_OFF and job.state_reason is None
    site.step(4)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == old and len(job.instances) == 1
    with pytest.raises(InvalidState, match="isn't moving"):
        job_moves.stop(db_session, member, job=job, now=site.now)


def test_a_move_can_not_be_stopped_once_the_job_left(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    _ask(site, member, job)
    site.krater()
    site.now += timedelta(seconds=10)
    site.beat()
    site.krater()
    with pytest.raises(InvalidState, match="has left its machine already"):
        job_moves.stop(db_session, member, job=job, now=site.now)


def test_who_may_ask(db_session, member, admin, reviewer, project, partner) -> None:  # noqa: F811
    site = Site(db_session, partner, names=("m-1", "m-2", "m-3"))
    job = _start(site, member, project)
    # The last of the two in line: Krater's own choice would be the other.
    chosen = max(f"{CODE}/{name}" for name in site.up if name != _on(site, job))
    with pytest.raises(NotAllowed):
        _ask(site, reviewer, job)
    with pytest.raises(NotAllowed, match="choose the machine"):
        _ask(site, member, job, machine=chosen)
    with pytest.raises(ValidationFailed) as refused:
        _ask(site, admin, job)
    assert "reason" in refused.value.errors
    with pytest.raises(ValidationFailed) as refused:
        _ask(site, admin, job, reason="Needed.", machine=f"{CODE}/{_on(site, job)}")
    assert "machine" in refused.value.errors
    move = _ask(site, admin, job, reason="Needed elsewhere.", machine=chosen)
    site.step(8)
    assert move.state == MOVE_DONE and _instance(db_session, job).provider_machine_id == chosen
    audited = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "compute_job_move")).one()
    assert audited.reason == "Needed elsewhere." and audited.payload["machine"] == chosen
    assert "asked by an admin. Reason: Needed elsewhere." in _texts(db_session, job)
    assert CODE not in _texts(db_session, job)


def test_a_chosen_machine_that_is_busy(db_session, member, admin, project, partner) -> None:  # noqa: F811
    site = Site(db_session, partner, names=("m-1", "m-2", "m-3"))
    job = _start(site, member, project)
    busy = _job(db_session, member, project, name="busy", num_gpus=2)
    site.step(3)
    move = _ask(site, admin, job, reason="Needed.", machine=f"{CODE}/{_on(site, busy)}")
    site.step(2)
    assert move.state == MOVE_CALLED_OFF and "the chosen machine isn't free" in move.outcome
    assert job.state is ComputeJobState.RUNNING


def test_what_can_not_move(db_session, member, project, site) -> None:
    site.machines()
    job = _job(db_session, member, project)
    with pytest.raises(InvalidState, match="this one is queued"):
        _ask(site, member, job)
    site.krater()
    site.step()
    with pytest.raises(InvalidState):
        _ask(site, member, job)
    site.phase = "restoring"
    site.step(2)
    with pytest.raises(InvalidState, match="still gets its files"):
        _ask(site, member, job)
    job.provider = "vast"
    with pytest.raises(InvalidState, match="can't be moved by hand"):
        _ask(site, member, job)


def test_a_process_that_can_not_be_killed_does_not_keep_the_job_for_good(db_session, member, project, site) -> None:
    """A crashed GPU driver can leave one: the old machine then says "not available" and goes on reporting the job."""
    job = _start(site, member, project)
    old = _on(site, job)
    site.stuck.add(old)
    move = _ask(site, member, job)
    site.step(1)
    site.closed.add(old)
    site.step(int(KILLED_WITHIN / timedelta(seconds=30)) - 2)
    assert move.state == MOVE_SWITCHING and job.state is ComputeJobState.QUEUED
    site.check = lambda: None  # the process is still there
    site.step(8)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING and _on(site, job) != old


@pytest.mark.parametrize("which", ["old", "new"])
def test_a_machine_that_loses_its_gpu_after_the_job_moved(db_session, member, project, site, which) -> None:
    """The agent says "not available" for a lost GPU, as when the partner takes the machine back."""
    job = _start(site, member, project)
    old, new = _on(site, job), _other(site, job)
    move = _ask(site, member, job)
    site.step(6)
    assert move.state == MOVE_DONE and _on(site, job) == new
    site.closed.add(old if which == "old" else new)
    site.step(6)
    if which == "old":
        assert job.state is ComputeJobState.RUNNING and _on(site, job) == new
        return
    assert job.state is ComputeJobState.QUEUED  # not back to the one it left
    site.closed.clear()
    site.step(6)
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == new


def test_a_machine_that_comes_back_gets_its_time_to_stop_the_command(db_session, member, project, site) -> None:
    """Silent for a while after the job left it: the time for the kill counts from when it hears of the stop."""
    job = _start(site, member, project)
    old = _on(site, job)
    move = _ask(site, member, job)
    site.krater()
    site.now += timedelta(seconds=10)
    site.beat()
    site.krater()
    assert move.state == MOVE_SWITCHING
    site.silent.add(old)
    site.step(int(GIVEN_UP / timedelta(seconds=30)) - 3)
    site.silent.clear()
    site.stuck.add(old)  # it is back, and its command takes a few minutes to end
    site.step(8)
    assert move.state == MOVE_SWITCHING and job.state is ComputeJobState.QUEUED
    site.stuck.clear()
    site.step(5)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING


def test_an_ended_assignment_is_stopped_only_when_its_machine_says_so(db_session, member, project, site) -> None:
    job = _start(site, member, project)
    row = _instance(db_session, job)
    site.client._clock.now = site.now
    assert not site.client.stopped(row.provider_instance_id)
    site.client.destroy_instance(row.provider_instance_id)
    assert not site.client.stopped(row.provider_instance_id)
    site.step(2)
    assert site.client.stopped(row.provider_instance_id)
    assert db_session.scalars(sa.select(PartnerAssignment.released_at)).first() is not None


def test_no_other_job_takes_the_budget_of_a_job_between_two_machines(db_session, member, project, partner) -> None:  # noqa: F811
    site = Site(db_session, partner, names=("m-1", "m-2", "m-3"))
    job = _start(site, member, project, max_runtime_minutes=26 * 24 * 60)
    other = _job(db_session, member, project, name="next", max_runtime_minutes=26 * 24 * 60)
    db_session.execute(
        sa.update(ComputeJob).where(ComputeJob.id == job.id).values(hold_cents=10_000)
    )  # all of it, so that the other one can't have its first hour
    db_session.refresh(job)
    move = _ask(site, member, job)
    site.krater()
    site.now += timedelta(seconds=10)
    site.beat()
    site.krater()
    assert move.state == MOVE_SWITCHING and job.state is ComputeJobState.QUEUED
    assert other.state is ComputeJobState.QUEUED and "Waiting for budget" in other.state_reason
    assert compute_jobs.held_cents(db_session, project.id) >= 9_990
    site.step(5)
    assert move.state == MOVE_DONE and job.state is ComputeJobState.RUNNING


@pytest.mark.parametrize("state", ["failed", "gone"])
def test_a_job_whose_own_image_is_gone_keeps_running(db_session, member, admin, project, site, state) -> None:
    job = _start(site, member, project)
    old = _on(site, job)
    definition = DefinitionFile(
        project_id=project.id,
        version=1,
        content="x",
        content_sha256="0" * 64,
        state="approved",
        submitted_by_id=member.user.id,
        created_at=site.now,
    )
    db_session.add(definition)
    db_session.flush()
    build = DefinitionBuild(
        definition_id=definition.id,
        state="ready",
        started_by_id=admin.user.id,
        expires_at=site.now + timedelta(days=9),
        created_at=site.now,
        sif_key="images/x.sif",
        sif_sha256="a" * 64,
        sif_bytes=5,
    )
    db_session.add(build)
    db_session.flush()
    job.definition_build = build
    db_session.commit()
    if state == "gone":
        build.sif_key = build.sif_sha256 = build.sif_bytes = None
    build.state = "failed"
    db_session.commit()
    move = _ask(site, member, job)
    site.step(2)
    assert move.state == MOVE_CALLED_OFF and "isn't in Krater's storage" in move.outcome
    assert job.state is ComputeJobState.RUNNING and _on(site, job) == old and _instance(db_session, job).is_live


def test_a_try_can_never_commit(db_session, member, project, site, monkeypatch) -> None:
    job = _start(site, member, project)
    move = _ask(site, member, job)
    monkeypatch.setattr(scheduler.Scheduler, "_scan_refused", lambda self, *_, **__: self.session.commit())
    result = site.krater()
    assert result.errors == 1 and "must not commit" in result.problems[0]
    db_session.expire_all()
    assert job.state is ComputeJobState.RUNNING and _instance(db_session, job).is_live and move.state == MOVE_WAITING
