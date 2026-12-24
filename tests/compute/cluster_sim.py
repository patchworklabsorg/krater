"""A made-up site on which everything goes wrong by chance, from one seed: machines lose power or Krater, come back,
don't let go of a job, are taken back or signed out; jobs are queued, cancelled and given priorities; admins change
settings and stop compute; and some of it happens in the middle of a pass. `Sim.play` checks after every step what must
always hold, and `Sim.finish` that nothing is stuck: once the site is well again, every job ends.

Every request, poll and pass has a session of its own, as in production. `tests/compute/test_cluster_simulation.py`
runs one short seed. More by hand: `KRATER_SIM_SEEDS=100-120 KRATER_SIM_STEPS=700 uv run pytest <that file>`."""

from __future__ import annotations

import random
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import clusters
from krater.compute.cluster_schedule import ASKED
from krater.compute.scheduler import MADE_ROOM
from krater.models import (
    ComputeCluster,
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeProviderSettings,
    PartnerAssignment,
    PartnerMachine,
    Project,
)
from krater.models.compute_cluster import ACTIVE_CLUSTER_STATES
from krater.models.compute_job import ACTIVE_JOB_STATES, FINISHED_JOB_STATES
from krater.partner import machine_tokens
from krater.partner.client import PartnerClient
from krater.partner.sites import BusyTimes
from krater.services import compute_halt, compute_jobs, partner_usage, provider_settings, queue_priority
from krater.services.actor import Actor
from krater.services.errors import NotAllowed
from tests.compute.fleet import STEP, Fleet, Machine, Runner
from tests.partner.support import Clock, make_sites, own_token


class Sim(Fleet):
    def __init__(
        self, seed: int, make_session: Callable[[], Session], actors: dict[str, Actor], projects: list, now: datetime
    ) -> None:
        self.pick = random.Random(seed)
        self.make_session, self.actors, self.projects = make_session, actors, projects
        self._session: Session | None = None
        self.seed = seed
        self.left: dict[uuid.UUID, int] = {}  # by job, or by cluster: the seconds that its command still takes
        self.wedged: dict[str, datetime] = {}  # machines whose agent can't end a job until then
        self.back: dict[str, datetime] = {}  # when a machine is well again
        self.halted_until: datetime | None = None
        self.log: list[str] = []
        self.blackouts: list[dict] = []
        self.quiet = False
        self.names = 0
        clock = Clock(now)
        sites = self._sites()
        client = Racy(self, PartnerClient(sites, sessions=self._scope, busy=BusyTimes(), clock=clock))
        with self.request():
            super().__init__(None, sites, client, now, self.pick.randint(4, 7))
        for machine in self.machines.values():
            machine.polls_at = self.pick.choice([0, 10, 20])
            machine.gpus = self.pick.choice([2, 2, 2, 4])

    # -- Sessions --------------------------------------------------------------------------------------------------

    @property
    def session(self) -> Session:
        assert self._session is not None, "outside a request"
        return self._session

    @session.setter
    def session(self, value) -> None:
        pass

    @contextmanager
    def request(self) -> Iterator[Session]:
        before, self._session = self._session, self.make_session()
        try:
            yield self._session
            self._session.commit()
        finally:
            self._session.close()
            self._session = before

    @contextmanager
    def _scope(self) -> Iterator[Session]:
        with self.request() as session:
            yield session

    def _sites(self):
        halves = [("00:00", "12:00"), ("12:00", "00:00")]
        days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        windows = [{"days": days, "start": start, "end": end} for start, end in halves]
        return make_sites(windows=windows, blackouts=self.blackouts)

    # -- Time ------------------------------------------------------------------------------------------------------

    def tick(self) -> None:
        self.now += STEP
        if not self.quiet:
            self._heal()
            if self.pick.random() < 0.2:
                self._event()
        with self.request():
            hurry = clusters.waits_for_machines(self.session)
        for machine in self.machines.values():
            if not machine.on or machine.away:
                self._work(machine)
                continue
            for key, runner in list(machine.runners.items()):
                with self.request():
                    runner.step()
                if runner.exited:
                    machine.jobs[key] = "exited"
            self._work(machine)
            if self.now.second % 30 == machine.polls_at or hurry:
                self._agent(machine)
        if self.now.second == 0:
            self._pass()
        elif self.now.second % 20 == 0:
            with self.request():
                soon = clusters.in_motion(self.session)
            if soon:
                self._pass(only_clusters=True)
        self.check()

    def _agent(self, machine: Machine) -> None:
        if machine.name not in self.known():
            return  # signed out: Krater refuses its polls
        held = dict(machine.jobs) if machine.name in self.wedged else {}
        with self.request():
            self._poll(machine)
        for key in held:
            machine.jobs.setdefault(key, "running")  # its processes don't end

    def known(self) -> set[str]:
        with self.request() as session:
            found = session.scalars(sa.select(PartnerMachine).where(PartnerMachine.trusted))
            return {machine.machine_key for machine in found}

    def _pass(self, *, only_clusters: bool = False) -> None:
        with self.request():
            result = self.a_pass(only_clusters=only_clusters)
        self.expect(not result.problems, f"the pass failed: {result.problems}")
        self._check_asked()

    def _work(self, machine: Machine) -> None:
        """The commands go on, whether or not Krater hears of it."""
        if not machine.on:
            return
        for runner in list(machine.runners.values()):
            if runner.exited:
                continue
            if runner.number is None:
                key = uuid.UUID(runner.info.job_id)
                self.left[key] -= 10
                if self.left[key] <= 0 and not machine.away and self.now.second % 30 == 0:
                    with self.request():
                        self._leaves(runner, 0)
            elif runner.running and runner.number == 1:
                key = self._cluster_of(runner)
                self.left[key] -= 10
                if self.left[key] <= 0:
                    for each in self.runners():
                        if each.running and each.number is not None and self._cluster_of(each) == key:
                            each.end(0)

    @staticmethod
    def _leaves(runner: Runner, code: int) -> None:
        with suppress(NotAllowed):  # the machine may not be Krater's any more
            runner._leave(code)

    def _cluster_of(self, runner: Runner) -> uuid.UUID:
        return uuid.UUID(runner.machine.cluster_of(runner.token))

    # -- What goes wrong -------------------------------------------------------------------------------------------

    def _heal(self) -> None:
        for name, at in list(self.back.items()):
            if self.now >= at:
                self._well(name)
        for name, at in list(self.wedged.items()):
            if self.now >= at:
                self._let_go(name)
        if self.halted_until is not None and self.now >= self.halted_until:
            self._end_halt()

    def _well(self, name: str) -> None:
        self.back.pop(name, None)
        machine = self.machines[name]
        if not machine.on:
            machine.jobs.clear()
            machine.runners.clear()
        machine.on, machine.away, machine.available = True, False, True
        self.unheard = None if self.unheard == name else self.unheard
        with self.request() as session:
            row = session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == name))
            if not row.trusted:
                row.token_sha256, row.token_at = machine_tokens.digest(own_token(name)), self.now

    def _let_go(self, name: str) -> None:
        self.wedged.pop(name)
        machine = self.machines[name]
        for key in [key for key in machine.jobs if key not in machine.runners]:
            del machine.jobs[key]

    def _end_halt(self) -> None:
        self.halted_until = None
        with self.request() as session:
            compute_halt.resume(session, self._as("admin"), reason="Back on.", now=self.now)

    def _as(self, who: str) -> Actor:
        actor = self.actors[who]
        return Actor(
            user=self.session.get(type(actor.user), actor.user.id), groups=actor.groups, name=actor.name, email=None
        )

    def _event(self) -> None:
        chances = {
            self._single: 22,
            self._cluster: 14,
            self._lose: 10,
            self._cut: 6,
            self._outage: 2,
            self._take: 4,
            self._wedge: 3,
            self._mute: 3,
            self._sign_out: 2,
            self._crash: 2,
            self._cancel: 1.5,
            self._priority: 6,
            self._setting: 6,
            self._halt: 1.5,
            self._window: 1,
            self._limits: 2,
        }
        what = self.pick.choices(list(chances), list(chances.values()))[0]
        said = what()
        if said:
            self.log.append(f"{self.now:%d %H:%M:%S} {what.__name__[1:]} {said}")

    def _minutes(self, low: float, high: float) -> timedelta:
        return timedelta(minutes=self.pick.uniform(low, high))

    def _well_ones(self) -> list[str]:
        return [name for name in self.machines if name not in self.back and name not in self.wedged]

    def _spec(self) -> dict:
        return {
            "max_wait_minutes": self.pick.choice([5, 60, 600]),
            "on_max_wait": self.pick.choice([ComputeEscalation.CANCEL, ComputeEscalation.KEEP_WAITING]),
            "max_runtime_minutes": self.pick.choice([30, 60, 120, 600]),
        }

    def _submit(self, **spec) -> ComputeJob:
        from tests.compute.test_scheduler import _submit

        project = self.session.get(Project, self.pick.choice(self.projects))
        self.names += 1
        return _submit(
            self.session,
            self._as("member"),
            project,
            now=self.now,
            name=f"job-{self.names}",
            provider="partner",
            gpu_names=("RTX 3090",),
            target_microusd=0,
            max_microusd=0,
            **{**self._spec(), **spec},
        )

    def _single(self) -> str | None:
        with self.request() as session:
            waiting = session.scalar(
                sa.select(sa.func.count()).where(
                    ComputeJob.state == ComputeJobState.QUEUED, ComputeJob.cluster_id.is_(None)
                )
            )
            if waiting >= 8:
                return None
            job = self._submit(num_gpus=self.pick.choice([1, 1, 2]))
            self.left[job.id] = self.pick.choice([120, 600, 1800, 7200])
            return job.name

    def _cluster(self) -> str | None:
        with self.request() as session:
            if session.scalar(sa.select(sa.func.count()).where(ComputeCluster.ended_at.is_(None))) >= 3:
                return None
            if session.get(ComputeProviderSettings, "partner").max_cluster_machines is None:
                return None
            wait = self.pick.choice([5, 600, 600])
            job = self._submit(num_gpus=2, machines=self.pick.randint(2, len(self.machines)), max_wait_minutes=wait)
            self.left[job.cluster_id] = self.pick.choice([600, 2400, 7200])
            return f"{job.name} on {job.cluster.machines}"

    def _hurt(self, low: float, high: float) -> str | None:
        names = self._well_ones()
        if len(names) <= len(self.machines) // 2:
            return None  # with fewer than that no cluster would ever run
        name = self.pick.choice(names)
        self.back[name] = self.now + self._minutes(low, high)
        return name

    def _lose(self) -> str | None:
        if (name := self._hurt(0.5, 25)) is not None:
            self.machines[name].on = False
        return name

    def _cut(self) -> str | None:
        if (name := self._hurt(0.5, 12)) is not None:
            self.machines[name].away = True
        return name

    def _outage(self) -> str:
        until = self.now + self._minutes(1, 9)
        for name in self._well_ones():
            self.machines[name].away, self.back[name] = True, until
        return f"until {until:%H:%M:%S}"

    def _take(self) -> str | None:
        if (name := self._hurt(1, 20)) is not None:
            self.machines[name].available = False
        return name

    def _mute(self) -> str | None:
        if self.unheard is None and (name := self._hurt(1, 6)) is not None:
            self.unheard = name
            return name
        return None

    def _wedge(self) -> str | None:
        names = self._well_ones()
        if not names:
            return None
        name = self.pick.choice(names)
        self.wedged[name] = self.now + self._minutes(5, 50)
        return name

    def _sign_out(self) -> str | None:
        if (name := self._hurt(1, 15)) is not None:
            with self.request() as session:
                row = session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == name))
                machine_tokens.cancel(session, self._as("admin"), row.id, reason="Lost.")
        return name

    def _crash(self) -> str | None:
        running = [each for each in self.runners() if each.number is not None and each.running]
        if not running:
            return None
        runner = self.pick.choice(running)
        runner.end(1)
        return f"machine {runner.number}"

    def _alive(self, session: Session) -> list[ComputeJob]:
        """The jobs that aren't over, in one order for every run: a cluster by its first row."""
        stmt = sa.select(ComputeJob).where(ComputeJob.state.not_in(FINISHED_JOB_STATES)).order_by(ComputeJob.name)
        return [
            job
            for job in session.scalars(stmt)
            if job.cluster is None or (job.cluster_number == 1 and not job.cluster.is_final)
        ]

    def _cancel(self) -> str | None:
        with self.request() as session:
            alive = self._alive(session)
            if not alive:
                return None
            job = self.pick.choice(alive)
            compute_jobs.cancel_job(session, self._as("member"), job=job, now=self.now)
            return job.name

    def _priority(self) -> str | None:
        level = self.pick.randint(1, 5)
        with self.request() as session:
            if self.pick.random() < 0.3:
                project = session.get(Project, self.pick.choice(self.projects))
                queue_priority.set_for_project(session, self._as("admin"), project, level, reason="So.")
                return f"{project.title}: {level}"
            alive = self._alive(session)
            if not alive:
                return None
            job = self.pick.choice(alive)
            queue_priority.set_for_job(session, self._as("admin"), job, level, reason="So.")
            return f"{job.name}: {level}"

    def _setting(self) -> str:
        with self.request() as session:
            row = session.get(ComputeProviderSettings, "partner")
            name = self.pick.choice(
                ["cluster_holds_machines", "cluster_stops_to_replace", "cluster_stops_to_start", "size", "price"]
            )
            if name == "size":
                row.max_cluster_machines = None if row.max_cluster_machines else 16
                return f"size {row.max_cluster_machines}"
            if name == "price":
                row.machine_hour_microusd = self.pick.choice([100_000, 150_000, 400_000])
                return f"price {row.machine_hour_microusd}"
            setattr(row, name, not getattr(row, name))
            return f"{name} {getattr(row, name)}"

    def _halt(self) -> str | None:
        if self.halted_until is not None:
            return None
        mode = self.pick.choice(compute_halt.STOP_MODES)
        with self.request() as session:
            compute_halt.pause(session, self._as("admin"), reason="Off.", now=self.now, mode=mode)
        self.halted_until = self.now + self._minutes(1, 15)
        return mode

    def _window(self) -> str | None:
        if self.blackouts and datetime.fromisoformat(self.blackouts[-1]["end"]) > self.now:
            return None
        start = self.now + timedelta(minutes=35)
        self.blackouts.append({"start": start.isoformat(), "end": (start + timedelta(minutes=20)).isoformat()})
        self.sites = self.client.sites = self._sites()
        return f"closes at {start:%H:%M:%S}"

    def _limits(self) -> str | None:
        with self.request() as session:
            alive = list(session.scalars(sa.select(ComputeJob).where(ComputeJob.state == ComputeJobState.RUNNING)))
            if not alive:
                return None
            job = self.pick.choice(sorted(alive, key=lambda each: each.name))
            spent = job.whole.spend_cents
            compute_jobs.change_limits(
                session, self._as("member"), job=job, now=self.now, max_runtime_minutes=240, max_spend_cents=spent + 20
            )
            return job.name

    def race(self) -> None:
        """Something that lands while a pass runs."""
        if self.quiet or self.pick.random() > 0.1:
            return
        what = self.pick.choice([self._cancel, *[self._lose, self._take, self._sign_out, self._beats] * 3])
        said = what()
        if said:
            self.log.append(f"{self.now:%d %H:%M:%S} in the pass: {what.__name__[1:]} {said}")

    def _beats(self) -> str:
        for runner in self.runners():
            if not runner.machine.away:
                with self.request():
                    runner.step()
        return "all runners"

    # -- What must always hold -------------------------------------------------------------------------------------

    def fail(self, why: str) -> None:
        with self.request() as session:
            state = [
                f"  {j.name} #{j.cluster_number or '-'} {j.state.value}: {j.state_reason}"
                for j in session.scalars(
                    sa.select(ComputeJob).where(ComputeJob.state.not_in(FINISHED_JOB_STATES)).order_by(ComputeJob.name)
                )
            ]
            state += [
                f"  {c.name} {c.state.value} held {c.held_machines}: {c.state_reason}"
                for c in session.scalars(sa.select(ComputeCluster).where(ComputeCluster.ended_at.is_(None)))
            ]
        raise AssertionError("\n".join([f"seed {self.seed}, {self.now:%d %H:%M:%S}: {why}", *self.log[-25:], *state]))

    def expect(self, fine: bool, why: str) -> None:
        if not fine:
            self.fail(why)

    def check(self) -> None:
        with self.request() as session:
            self._check_gpus(session)
            self._check_jobs(session)
            self._check_clusters(session)

    def _check_gpus(self, session: Session) -> None:
        given: dict[tuple, str] = {}
        rows = {
            str(row.id): row
            for row in session.scalars(sa.select(PartnerAssignment).where(PartnerAssignment.released_at.is_(None)))
        }
        for key, row in rows.items():
            if row.ended_at is None:
                for gpu in row.gpu_indexes:
                    other = given.setdefault((row.machine_id, gpu), key)
                    self.expect(other == key, f"GPU {gpu} of {row.machine.machine_key} is given twice")
                if row.launch["cluster"]:
                    alone = [r for r in rows.values() if r.machine_id == row.machine_id and r.ended_at is None]
                    self.expect(len(alone) == 1, f"{row.machine.machine_key} has a cluster and another job")
        for machine in self.machines.values():
            used: set[int] = set()
            for key, runner in machine.runners.items():
                if runner.exited or not machine.on:
                    continue
                row = session.get(PartnerAssignment, uuid.UUID(key))
                self.expect(not used & set(row.gpu_indexes), f"two jobs work on a GPU of {machine.name}")
                used |= set(row.gpu_indexes)

    def _check_jobs(self, session: Session) -> None:
        live = {}
        rows = sa.select(ComputeInstance).where(
            ComputeInstance.state.not_in([ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED])
        )
        for row in session.scalars(rows):
            self.expect(row.job_id not in live, f"{row.job.name} has two machines")
            live[row.job_id] = row
        for job in session.scalars(sa.select(ComputeJob).where(ComputeJob.state.not_in(FINISHED_JOB_STATES))):
            row = live.get(job.id)
            if job.state is ComputeJobState.QUEUED:
                self.expect(row is None, f"{job.name} is queued and has a machine")
                self.expect(job.hold_cents == 0, f"{job.name} is queued and holds budget")
            else:
                self.expect(job.state in ACTIVE_JOB_STATES and row is not None, f"{job.name} has no machine")

    def _check_clusters(self, session: Session) -> None:
        active: set[uuid.UUID] = set()
        for cluster in session.scalars(sa.select(ComputeCluster).where(ComputeCluster.ended_at.is_(None))):
            rows = [row for job in cluster.members if (row := clusters.current(job)) is not None]
            places = [row.provider_machine_id for row in rows]
            self.expect(len(cluster.members) == cluster.machines, f"{cluster.name} lost a row")
            self.expect(len(set(places)) == len(places), f"{cluster.name} has a machine twice")
            if cluster.state in ACTIVE_CLUSTER_STATES:
                self.expect(cluster.project_id not in active, "a project runs two clusters")
                active.add(cluster.project_id)
            if cluster.state is ComputeClusterState.REPLACING:
                self.expect(cluster.degraded_at is not None, f"{cluster.name} is short since nobody knows when")
            self.expect((cluster.held_machines or 0) <= cluster.machines, f"{cluster.name} holds more than it needs")

    def _check_asked(self) -> None:
        with self.request() as session:
            settings = provider_settings.get(session, "partner")
            asked = sa.select(ComputeEvent, ComputeJob).join(ComputeJob, ComputeJob.id == ComputeEvent.job_id)
            for event, job in session.execute(asked.where(ComputeEvent.kind == ASKED, ComputeEvent.at == self.now)):
                cluster = session.get(ComputeCluster, uuid.UUID(event.payload["cluster_id"]))
                self.expect(job.cluster_id is None, "a cluster made room")
                mine, theirs = queue_priority.of_job(session, cluster.members[0]), queue_priority.of_job(session, job)
                self.expect(theirs <= mine, f"{job.name} ({theirs}) made room for {cluster.name} ({mine})")
                allowed = settings.cluster_stops_to_start or (
                    settings.cluster_stops_to_replace and cluster.state is not ComputeClusterState.QUEUED
                )
                self.expect(allowed, f"{job.name} made room, and the settings don't allow it")

    def check_history(self) -> None:
        """Every machine costs its price for the time that it ran, once, and the sums are right. No job that made room
        ended for its max wait."""
        with self.request() as session:
            for job in session.scalars(sa.select(ComputeJob).where(ComputeJob.name.like("job-%"))):
                if "free at once within" in (job.state_reason or "") or "was free within" in (job.state_reason or ""):
                    left = job.instances[-1].destroy_reason if job.instances else None
                    self.expect(left != MADE_ROOM, f"{job.name} made room and was cancelled: {job.state_reason}")
                total = 0
                for row in job.instances:
                    total += row.accrued_microusd
                    began = min((t for t in (row.running_since, row.runner_started_at) if t is not None), default=None)
                    until = row.destroyed_at or row.accrued_until
                    seconds = (until - began).total_seconds() if began is not None and until is not None else 0
                    due = row.gpu_microusd * max(seconds, 0) / 3600
                    # A runner that starts and a pass that sees it are at most a pass apart.
                    self.expect(
                        abs(row.accrued_microusd - due) <= row.gpu_microusd * 65 / 3600 + 50,
                        f"{job.name}: {row.label} cost {row.accrued_microusd}, not {due:.0f}",
                    )
                self.expect(job.spend_cents == -(-total // 10_000), f"{job.name}: its machines cost {total}")

    # -- The run ---------------------------------------------------------------------------------------------------

    def play(self, steps: int) -> None:
        for each in (self._cluster, self._single, self._single, self._cluster, self._single):
            each()
        for _ in range(steps):
            self.tick()
        self.check_history()

    def finish(self) -> None:
        """All is well again, nobody does anything more, and every command soon ends. Then every job must end."""
        self.quiet = True
        for name in list(self.machines):
            self._well(name)
        for name in list(self.wedged):
            self._let_go(name)
        if self.halted_until is not None:
            self._end_halt()
        with self.request() as session:
            session.get(ComputeProviderSettings, "partner").max_cluster_machines = 16  # else those in the queue wait
            for row in session.scalars(sa.select(PartnerMachine).where(PartnerMachine.cluster_benched_at.is_not(None))):
                partner_usage.clear_for_clusters(session, self._as("admin"), row.id, reason="Fine.", now=self.now)
        self.left = {key: min(seconds, 120) for key, seconds in self.left.items()}
        self.log.append(f"{self.now:%d %H:%M:%S} all is well")
        until = self.now + timedelta(hours=6)
        while self.now < until:
            for _ in range(30):
                self.tick()
            with self.request() as session:
                waiting = list(
                    session.scalars(sa.select(ComputeJob).where(ComputeJob.state.not_in(FINISHED_JOB_STATES)))
                )
                if all("budget" in (job.state_reason or "") for job in waiting):
                    break
        else:
            self.fail("something is stuck")
        with self.request() as session:
            for job in [session.get(ComputeJob, each.id) for each in waiting]:
                if job.state is ComputeJobState.QUEUED and (job.cluster is None or not job.cluster.is_final):
                    compute_jobs.cancel_job(session, self._as("member"), job=job, now=self.now)
        self.check_history()


class Racy:
    """The provider's client, with things that land just before and after a call: the scheduler has committed there."""

    def __init__(self, sim: Sim, client: PartnerClient) -> None:
        self._sim, self._client = sim, client

    @property
    def sites(self):
        return self._client.sites

    @sites.setter
    def sites(self, value) -> None:
        self._client.sites = value

    def __getattr__(self, name: str):
        found = getattr(self._client, name)
        if name not in ("create_group", "create_instance", "list_instances"):
            return found

        def call(*args, **kwargs):
            self._sim.race()
            answer = found(*args, **kwargs)
            self._sim.race()
            return answer

        return call


__all__ = ["Sim"]
