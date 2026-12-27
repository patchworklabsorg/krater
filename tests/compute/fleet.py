"""A made-up site for the cluster tests: machines whose agents poll Krater, and runners that do what the Go runner does
(`runner/cluster.go`), on a clock that the test moves."""

from __future__ import annotations

import base64
import itertools
import uuid
from datetime import datetime, timedelta

from krater.compute import clusters, runner_api, scheduler
from krater.config import get_settings
from krater.models import ComputeInstance, PartnerAssignment
from krater.partner.room import NO_DISK
from krater.services.errors import NotAllowed
from tests.compute.conftest import current_weave
from tests.compute.test_partner_provider import RUN_SETTINGS
from tests.compute.test_scheduler import RUNNER_SHA
from tests.partner.support import poll

STEP = timedelta(seconds=10)
STAGING_SAVES = timedelta(minutes=5)
_keys = itertools.count(1)


def new_key() -> str:
    return base64.b64encode(next(_keys).to_bytes(32, "big")).decode()


class Runner:
    """One runner, from its start to its exit."""

    def __init__(self, fleet: Fleet, machine: Machine, token: str) -> None:
        self.fleet, self.machine, self.token = fleet, machine, token
        self.round = 0
        self.key = ""
        self.running = False  # its command
        self.ended: int | None = None  # the command's exit code, until Krater says what it means
        self.exited = False
        self.util: float = 90.0
        self.files: tuple[int, int] | None = None  # how much of its large files is there, while they arrive
        self.last_code = 0
        self.ready: dict | None = None
        self.info = runner_api.start(fleet.session, self._instance(), now=fleet.now, settings=get_settings())
        self.number = self.info.cluster["number"] if self.info.cluster else None
        self.saved = False
        self.steps: dict[int, int] = {}  # in its job's folder: step -> the round in which it was saved
        self.cluster = machine.cluster_of(token) if fleet.copying else None

    def _have(self) -> dict:
        """What a runner that copies says (`clusterTeam.have` in Go). Without `fleet.copying` it is one from before."""
        if not self.fleet.copying:
            return {"steps": self.machine.steps}
        copies = {
            str(n): {str(step): round_ for step, (round_, _) in steps.items()} for n, steps in self._copies().items()
        }
        stored = sorted(self.fleet.stored.get(self.number, {}))
        return {"steps": sorted(self.steps), "stored": stored, "copies": copies, "fetches": True, "keeps": True}

    def _copies(self) -> dict[int, dict[int, tuple[int, int]]]:
        """The cluster's folder on its machine: number -> step -> (the round of the copy, of the save)."""
        return self.machine.copies.setdefault(self.cluster, {})

    def save(self, step: int) -> None:
        self.steps[step] = self.round

    def keep_own(self) -> None:
        for step in sorted(self.steps)[-3:]:
            self._copies().setdefault(self.number, {})[step] = (self.round, self.steps[step])

    def _copy(self, said: dict) -> None:
        order, kept = said.get("copy"), said.get("keep") or []
        if len(kept) >= 2:
            for steps in self._copies().values():
                for step in [step for step in steps if step < min(kept)]:
                    del steps[step]
        if order and order["step"] in self.steps and self.hears(order["to"]):
            other = self.fleet.runner(order["to"])
            other._copies().setdefault(self.number, {})[order["step"]] = (self.round, self.steps[order["step"]])

    def _fetch(self) -> bool:
        """Get the round's step, when this machine lacks it."""
        at = self.ready["resume_step"]
        gone = lambda step: at is None or step > at  # noqa: E731
        self.steps = {step: saved for step, saved in self.steps.items() if not gone(step)}
        stored = self.fleet.stored.get(self.number, {})
        for steps in (stored, *self._copies().values()):
            for step in [step for step in steps if gone(step)]:
                del steps[step]
        for each in self.ready["fetch"]:
            if each["machine"] != self.number:
                continue
            step, source = each["step"], each["from"]
            if self.machine.name in self.fleet.full and source != self.number:
                said = {"round": self.round, "step": step, "from": source, "full": True}
                clusters.fetch_failed(self.fleet.session, self._instance(), said, now=self.fleet.now)
                return False
            if source == 0:
                self.steps[step] = stored[step]
            elif source == self.number:
                self.steps[step] = self._copies()[self.number].pop(step)[1]
            elif source in self.fleet.broken:
                said = {"round": self.round, "step": step, "from": source}
                clusters.fetch_failed(self.fleet.session, self._instance(), said, now=self.fleet.now)
                return False
            else:
                self.steps[step] = self.fleet.runner(source)._copies()[self.number][step][1]
        assert at is None or at in self.steps
        return True

    def _instance(self) -> ComputeInstance:
        return runner_api.authenticate(self.fleet.session, self.token)

    def step(self) -> None:
        if self.exited:
            return
        try:
            self._step()
        except NotAllowed:  # the machine isn't Krater's any more
            self.running, self.exited = False, True
            if self.fleet.copying and self.number is not None:
                self.keep_own()

    def _step(self) -> None:
        session, now = self.fleet.session, self.fleet.now
        beat: dict = {"phase": "running", "gpu_util": self.util}  # also before its command runs
        if self.files is not None:
            beat["files_bytes"], beat["files_total"] = self.files
        if self.running:
            silent = [peer["number"] for peer in self.ready["peers"] if not self.hears(peer["number"])]
            beat["cluster"] = {"round": self.round, "silent": sorted(silent)}
            if self.fleet.copying:
                beat["cluster"].update(self._have())
        reply = runner_api.heartbeat(session, self._instance(), beat, now=now)
        if reply.sync:
            runner_api.synced(session, self._instance(), now=now)
            self.saved = True
        if reply.stop:
            self.running, self.exited = False, True
            if self.fleet.copying and self.number is not None:
                self.keep_own()
            return
        if self.running and self.fleet.copying and reply.cluster["round"] == self.round:
            self._copy(reply.cluster)
        if self.number is None:
            if self.ended is not None:
                self._leave(self.ended)
            return
        if reply.cluster["state"] == "over":
            return self._leave(self.last_code if self.ended is not None else 143 if self.running else 0)
        if self.ended is not None:
            verdict = clusters.command_ended(
                session, self._instance(), {"round": self.round, "exit_code": self.ended}, now=now
            )
            if verdict["state"] == "over":
                return self._leave(self.ended)
            if verdict["state"] == "again":
                self.ended = None
            return
        if self.running and reply.cluster["round"] != self.round:
            self.running = False
        if not self.running:
            if self.round != reply.cluster["round"]:
                self.round, self.key = reply.cluster["round"], new_key()
            answer = clusters.join(
                session,
                self._instance(),
                {"public_key": self.key, "addresses": self.machine.addresses, **self._have()},
                now=now,
            )
            if answer["state"] == "over":
                return self._leave(0)
            self.round = answer["round"]
            if answer["state"] == "ready":
                self.ready = answer
                self.running = self._fetch() if self.fleet.copying else True

    def hears(self, number: int) -> bool:
        return any(
            other.number == number
            and other.machine.name != self.fleet.unheard
            and other.round == self.round
            and (other.running or other.ended is not None)
            for other in self.fleet.runners()
        )

    def end(self, code: int) -> None:
        """Its command ends."""
        self.running, self.ended, self.last_code = False, code, code

    def _leave(self, code: int) -> None:
        self.running, self.exited = False, True
        runner_api.report_exit(self.fleet.session, self._instance(), code, now=self.fleet.now)


class Machine:
    def __init__(self, name: str, number: int) -> None:
        self.name = name
        self.on = True
        self.away = False  # it and its runners work, but don't reach Krater
        self.available = True
        self.gpus = 2
        self.loan: str | None = None  # where its agent says it is; None: it can't be lent to staging
        self.lent_at: datetime | None = None  # when it had no job left and went
        self.back_at: datetime | None = None  # when staging has given it back
        self.polls_at = 0  # the second at which its agent polls, and half a minute later again
        self.jobs: dict[str, str] = {}  # assignment id -> phase
        self.runners: dict[str, Runner] = {}
        self.steps: list[int] = []
        self.copies: dict[str, dict[int, dict[int, tuple[int, int]]]] = {}  # cluster -> what its folder holds
        self._clusters: dict[str, str] = {}
        self.images: list[str] | None = None  # whole ones on its disk; None: an agent from before it says so
        self.no_room = False  # its agent gives each new job back: the disk is full
        self.refusals = 0
        self.fetches_models = False
        self.model_parts = True
        self.model: dict | None = None  # the model that Krater's last answer wants it to download
        self.ahead: list[dict] = []  # what Krater's last answer wants it to download
        self.addresses = [{"address": f"10.9.0.{number}", "prefix": 24, "mbps": 1000}]

    def cluster_of(self, token: str) -> str | None:
        return self._clusters.get(token)


class Fleet:
    def __init__(self, session, sites, client, now: datetime, count: int) -> None:
        self.session, self.sites, self.client, self.now = session, sites, client, now
        self.machines = {f"m-{n:02}": Machine(f"m-{n:02}", n) for n in range(1, count + 1)}
        self.unheard: str | None = None  # the machine that no other machine hears, though Krater does
        self.passes = 0
        self.copying = False  # the runners copy checkpoints
        self.stored: dict[int, dict[int, int]] = {}  # in Krater's storage: number -> step -> the round of the save
        self.broken: set[int] = set()  # nobody gets a copy from these numbers' machines
        self.full: set[str] = set()  # the machines whose disk takes no checkpoint
        for machine in self.machines.values():
            self._poll(machine)

    def runners(self) -> list[Runner]:
        return [r for m in self.machines.values() if m.on for r in m.runners.values() if not r.exited]

    def runner(self, number: int) -> Runner:
        return next(r for r in self.runners() if r.number == number)

    def _poll(self, machine: Machine) -> None:
        reports = [
            {"id": key, "phase": phase, "detail": NO_DISK[0] if phase == "interrupted" else None}
            for key, phase in machine.jobs.items()
        ]
        answer = poll(
            self.session,
            self.sites,
            self.now,
            machine=machine.name,
            gpus=machine.gpus,
            available=machine.available,
            jobs=reports,
            clusters=list(machine.copies),
            images=machine.images,
            fetches_models=machine.fetches_models,
            loan=machine.loan,
            model_parts=machine.model_parts,
        )
        machine.ahead, machine.model = answer["prefetch"], answer["prefetch_model"]
        if machine.loan == "home" and answer["lend"]:
            assert machine.jobs == {}
            machine.loan, machine.available, machine.lent_at = "lent", False, self.now
        elif machine.loan == "lent" and not answer["lend"]:
            machine.loan, machine.back_at = "returning", self.now + STAGING_SAVES
        elif machine.loan == "returning" and self.now >= machine.back_at:
            machine.loan, machine.available, machine.lent_at = "home", True, None
        for cluster in answer["forget_clusters"]:
            del machine.copies[cluster]
        for key, phase in list(machine.jobs.items()):
            if phase == "exited" or key in answer["stop"]:
                machine.jobs.pop(key)
                runner = machine.runners.pop(key, None)
                if runner is not None and not runner.exited and self.copying:
                    runner.keep_own()  # the agent stops it
        for job in answer["jobs"]:
            if job["id"] in machine.jobs or "env" not in job:
                continue
            if machine.no_room:
                machine.jobs[job["id"]] = "interrupted"
                machine.refusals += 1
                continue
            machine.jobs[job["id"]] = "running"
            machine._clusters[job["env"]["KRATER_JOB_TOKEN"]] = job["cluster"]
            try:
                machine.runners[job["id"]] = Runner(self, machine, job["env"]["KRATER_JOB_TOKEN"])
            except NotAllowed:  # it ended before its runner started
                machine.jobs[job["id"]] = "exited"

    def schedule(self, *, only_clusters: bool = False) -> scheduler.PassResult:
        result = self.a_pass(only_clusters=only_clusters)
        assert result.problems == []
        return result

    def a_pass(self, *, only_clusters: bool = False) -> scheduler.PassResult:
        self.client._clock.now = self.now
        self.passes += 1
        return scheduler.run_all(
            self.session,
            RUN_SETTINGS,
            now=self.now,
            runner_sha256=RUNNER_SHA,
            weave_client=current_weave[0],
            clients={"partner": self.client},
            only_clusters=only_clusters,
        )

    def run(self, minutes: float) -> None:
        """Let time pass: runners every 10 seconds, agents every 30, a pass every minute, and between them the quick
        ones while a cluster waits."""
        for _ in range(int(minutes * 6)):
            self.now += STEP
            second = self.now.second
            hurry = clusters.waits_for_machines(self.session)
            for machine in self.machines.values():
                if not machine.on or machine.away:
                    continue
                for key, runner in list(machine.runners.items()):
                    runner.step()
                    if runner.exited:
                        machine.jobs[key] = "exited"
                if second % 30 == machine.polls_at or hurry:
                    self._poll(machine)
            if second == 0:
                self.schedule()
            elif second % 20 == 0 and clusters.in_motion(self.session):
                self.schedule(only_clusters=True)

    def where(self, job) -> str | None:
        """The machine that has `job` now."""
        self.session.refresh(job)
        row = clusters.current(job)
        if row is None or row.provider_instance_id is None:
            return None
        return self.session.get(PartnerAssignment, uuid.UUID(row.provider_instance_id)).machine.machine_key
