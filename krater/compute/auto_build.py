"""Building approved definition files with nobody there (docs/compute/definition-files.md, "Automatic builds").

An admin wants a build: by approving the file, or with the button on its page (`want`). The portal only writes that
down, since it holds no provider's key. The worker's pass (`run`, every minute) does the rest: it starts the build once
every gate of `definition_build.start` lets it, rents an empty machine (`krater.providers.builds`) that runs
`build_machine.py`, and deletes that machine whatever happens.

What keeps a machine from being left behind:

- **A machine's name is stored before the machine is asked for.** So the pass knows it after a crash or a lost answer.
- **Every pass starts from what the provider lists.** A machine that isn't the current one of an open build is deleted:
  after a success, a failure, a cancel, a revoked approval, or a build that moved on to another machine.
- **Nothing is rented while Krater can't list its machines.**

A machine that is lost (taken back, silent, or without what it needed) costs the build an attempt, and the next one runs
on a machine that the provider can't take back. Its ticket ends with it: each machine gets one of its own.
"""

from __future__ import annotations

import logging
import secrets
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import build_machine, definition_build
from krater.compute.image_room import Room
from krater.config import Settings, get_settings
from krater.models import DefinitionBuild, DefinitionFile, ProjectStatus, User
from krater.models.definition_file import BUILD_WAITING, DEFINITION_APPROVED
from krater.providers import BuildMachines, BuildOffer, Phase, ProviderError, ProviderRequestFailedError
from krater.providers.labels import owns
from krater.providers.types import Instance
from krater.services import audit, ops_alerts, users
from krater.services.actor import Actor
from krater.services.errors import (
    ClearanceCheckUnavailable,
    InvalidState,
    NotAllowed,
    ValidationFailed,
    VerificationRequired,
)
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore, StorageError
from krater.weave import WeaveClient, WeaveUnavailableError

logger = logging.getLogger(__name__)

AUDIT_WANTED = "definition_build_wanted"
AUDIT_NOT_WANTED = "definition_build_not_wanted"
#: How many machines one build may lose.
MAX_ATTEMPTS = 3
#: How long after a build couldn't start Krater asks again: each try asks Weave about the whole team.
WAIT_RETRY = timedelta(minutes=5)
#: How long an offer that had no machine is left out.
UNAVAILABLE_WINDOW = timedelta(hours=1)
#: Offers tried in one pass for one build.
MAX_CREATES = 4
#: No machine costs more than this in an hour, whatever a price list says.
MAX_HOURLY_MICROUSD = 1_000_000
#: A project in one of these can still be approved.
BEFORE_APPROVAL = (ProjectStatus.PENDING_REVIEW, ProjectStatus.CHANGES_REQUESTED)

#: What a build machine says it's doing, for the page, and how long it may take before Krater takes it for lost. `None`
#: is a machine that has said nothing yet. Building has the script's own limit first.
STAGES: dict[str | None, tuple[str, timedelta]] = {
    None: ("Starting the machine", timedelta(minutes=20)),
    "installing": ("Installing Apptainer", timedelta(minutes=30)),
    "fetching": ("Fetching the file and testing the storage", timedelta(minutes=20)),
    "building": ("Building", timedelta(seconds=build_machine.BUILD_SECONDS) + timedelta(minutes=15)),
    "uploading": ("Uploading the SIF", timedelta(hours=2)),
}
#: Why an open build has no machine (`DefinitionBuild.stage`).
NO_MACHINE = "no_machine"
OVER_LIMIT = "over_limit"
_WAITS = {
    NO_MACHINE: "No machine is free right now. Krater tries again every minute.",
    OVER_LIMIT: "This month's limit for build machines is reached. Krater goes on when it allows another one.",
}
#: What a machine may say went wrong, with Krater's words for it. Nothing else that a machine says is kept: the build
#: can make it say anything.
FAILURES = {
    "build": "Apptainer couldn't build the file. Build it on your own computer to see its output, then submit a "
    "corrected version.",
    "too_long": "The build took longer than 3 hours.",
    "disk_full": "The build filled the machine's disk.",
    "refused": "There is no space for the SIF: it is over 20 GB, over the project's storage quota, or Krater's storage "
    "is too full.",
    "firewall": "The build got root on its machine and changed its firewall. Nothing was uploaded.",
    "metadata": "The machine could reach its provider's metadata address, so Krater didn't use it.",
}
#: What a machine says when another machine may do better: they cost an attempt and end no build.
RETRY = {
    "install": "The machine couldn't install Apptainer.",
    "fetch": "The machine couldn't get the file from Krater, or couldn't reach its storage.",
    "upload": "The machine couldn't upload the SIF.",
}
_LOST = "The machine was lost."
_ALERTS = {"firewall", "metadata"}


def on() -> bool:
    """Whether Krater builds definition files itself."""
    settings = get_settings()
    return settings.compute_definition_files and settings.compute_definition_builder != "by_hand"


# -- The portal's side: what an admin wants --------------------------------------------------------------------------


def want(session: Session, actor: Actor, *, definition: DefinitionFile, now: datetime) -> None:
    """Have Krater build the approved `definition` as soon as it can, for an admin who may start its builds. The caller
    commits."""
    if not definition_build.can_start(actor, definition):
        raise NotAllowed("An admin who isn't on the project's team starts its builds.")
    if not on():
        raise InvalidState("Krater doesn't build definition files itself right now.")
    definition_build.lock_project(session, definition.project_id)
    session.refresh(definition, with_for_update=True)
    if not definition.approved:
        raise InvalidState(f"Version {definition.version} is {definition.state}: only an approved one can be built.")
    session.refresh(definition, ["builds"])
    if any(build.open for build in definition.builds):
        raise InvalidState("This version already has an open build. Cancel it first.")
    if definition.build_wanted_at is not None:
        raise InvalidState("Krater already starts a build of this version as soon as it can.")
    _want(definition, actor.user, now=now)
    audit.record(session, actor, AUDIT_WANTED, project=definition.project, payload=_payload(definition))
    session.flush()


def approved(actor: Actor, definition: DefinitionFile, *, now: datetime) -> None:
    """`actor` just approved `definition`: that is the build's start too, when they may start it. Any other reviewer's
    approval leaves the start to an admin."""
    if on() and definition_build.can_start(actor, definition):
        _want(definition, actor.user, now=now)


def stop_waiting(session: Session, actor: Actor, *, definition: DefinitionFile) -> None:
    """Take a wanted build back before it starts, by an admin. The caller commits."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can cancel a build.")
    definition_build.lock_project(session, definition.project_id)
    session.refresh(definition, with_for_update=True)
    if definition.build_wanted_at is None:
        raise InvalidState("No build of this version is waiting to start.")
    unwant(definition)
    audit.record(session, actor, AUDIT_NOT_WANTED, project=definition.project, payload=_payload(definition))
    session.flush()


def _want(definition: DefinitionFile, user: User, *, now: datetime) -> None:
    definition.build_wanted_at, definition.build_wanted_by_id = now, user.id
    definition.build_wait = definition.build_checked_at = None


def unwant(definition: DefinitionFile, wait: str | None = None) -> None:
    """No build is wanted any more. `wait` stays on the page as the reason."""
    definition.build_wanted_at = definition.build_wanted_by_id = definition.build_checked_at = None
    definition.build_wait = wait


def _payload(definition: DefinitionFile) -> dict:
    return {"definition": str(definition.id), "version": definition.version}


def describe(build: DefinitionBuild) -> str | None:
    """What an open automatic build is doing, for its page."""
    if not build.auto or build.state != BUILD_WAITING:
        return None
    if build.builder_ref is None:
        text = _WAITS.get(build.stage or "", "Krater is about to rent a machine.")
    elif build.stage in RETRY:
        text = f"{RETRY[build.stage]} Krater is about to rent another one."
    else:
        text = f"{STAGES.get(build.stage, STAGES[None])[0]}."
    return text if build.attempt == 1 else f"{text} Machine {build.attempt} of at most {MAX_ATTEMPTS}."


# -- The build machine's side ------------------------------------------------------------------------------------------


def progress(session: Session, build: DefinitionBuild, body: dict, *, now: datetime) -> None:
    """What the machine of `build` says it's doing, or why it stopped. `build` is from
    `definition_build.authenticate`, and the caller commits."""
    stage, failed = body.get("stage"), body.get("failed")
    if not build.auto:
        raise ValidationFailed({"stage": "Only a machine that Krater rented reports its progress."})
    if isinstance(failed, str) and failed in RETRY:
        build.stage, build.stage_at = failed, now  # the next pass deletes the machine and rents another
    elif isinstance(failed, str) and failed in FAILURES:
        definition_build.fail(build, FAILURES[failed], builder=definition_build.ByHand(), now=now)
        if failed in _ALERTS:
            ops_alerts.record_failure(session, "build_machine_unsafe", f"Build {build.id}: {FAILURES[failed]}", now=now)
    elif failed is None and isinstance(stage, str) and stage in STAGES:
        if build.stage != stage and build.stage not in RETRY:  # said again, it gets no more time
            build.stage, build.stage_at = stage, now
    else:
        raise ValidationFailed({"stage": "Krater doesn't know that stage."})
    session.flush()


def first_boot(ticket: str, base_url: str) -> str:
    """The script a new machine runs once, as root: the whole build, then a shutdown. A shutdown doesn't stop the bill
    everywhere, but it ends whatever the build left running until Krater deletes the machine."""
    program = Path(build_machine.__file__).read_text(encoding="utf-8")
    ends = ("KRATER_TICKET_END", "KRATER_PROGRAM_END")
    assert not any(end in program or end in ticket for end in ends)
    return "\n".join(
        [
            "#!/bin/sh",
            "# Krater: build one definition file (krater/compute/auto_build.py).",
            "umask 077",
            "exec >/var/log/krater-build.log 2>&1 </dev/null",
            f"cat > /root/krater-ticket <<'{ends[0]}'",
            ticket,
            ends[0],
            f"cat > /root/krater-build.py <<'{ends[1]}'",
            program.rstrip("\n"),
            ends[1],
            f"python3 -I /root/krater-build.py auto {shlex.quote(base_url)} /root/krater-ticket",
            "shutdown -h now",
            "",
        ]
    )


# -- The worker's pass -----------------------------------------------------------------------------------------------


@dataclass
class Result:
    started: int = 0
    rented: list[str] = field(default_factory=list)
    destroyed: list[str] = field(default_factory=list)
    #: What went wrong with the provider, for the admins' alert. Never a ticket or a script.
    problems: list[str] = field(default_factory=list)


class _Pass:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        machines: BuildMachines,
        *,
        weave_client: WeaveClient,
        store: ObjectStore,
        files: ObjectStore,
        room: Room,
        clock: Callable[[], datetime],
    ) -> None:
        self.session, self.settings, self.machines = session, settings, machines
        self.weave_client, self.store, self.files, self.room = weave_client, store, files, room
        self.clock = clock
        self.result = Result()

    # Each of these commits what it did, so that a failure later in the pass loses nothing.

    def run(self) -> Result:
        listed = {machine.id: machine for machine in self.machines.machines()}
        self._accrue(listed)
        for build_id in self._open_builds():
            self._watch(build_id, listed)
        self._sweep(listed)
        if on():
            self._start_wanted()
        for build_id in self._open_builds():
            self._rent(build_id)
        return self.result

    def _open_builds(self) -> list:
        found = self.session.scalars(
            sa.select(DefinitionBuild.id)
            .where(DefinitionBuild.auto, DefinitionBuild.state == BUILD_WAITING)
            .order_by(DefinitionBuild.created_at)
        ).all()
        self.session.commit()
        return list(found)

    def _locked(self, build_id, act: Callable[[DefinitionBuild], None]) -> DefinitionBuild | None:
        """`act` on the build under its locks, if it still waits for its machine, and commit."""
        build = self.session.get(DefinitionBuild, build_id)
        if build is None:
            return None
        definition_build.lock_project(self.session, build.definition.project_id)
        self.session.refresh(build, with_for_update=True)
        self.session.refresh(build.definition)
        self.session.refresh(build.definition.project)
        if build.state != BUILD_WAITING:
            self.session.commit()
            return None
        act(build)
        self.session.commit()
        return build

    def _problem(self, what: str, exc: Exception) -> None:
        logger.warning("krater.auto_build: %s: %s", what, exc)
        self.result.problems.append(f"{what}: {exc}")

    # -- What the machines cost

    def _accrue(self, listed: dict[str, Instance]) -> None:
        """Count every machine's price up to now, whatever became of its build. A machine that is no longer there is
        counted up to this pass, which found out."""
        now = self.clock()
        builds = self.session.scalars(
            sa.select(DefinitionBuild).where(DefinitionBuild.accrued_until.is_not(None)).with_for_update()
        ).all()
        for build in builds:
            self._count(build, now)
            if build.builder_ref not in listed and build.state != BUILD_WAITING:
                build.accrued_until = None  # an open build keeps it: `_watch` reads that its machine once came
        self.session.commit()

    @staticmethod
    def _count(build: DefinitionBuild, now: datetime) -> None:
        if build.accrued_until is None:
            return
        seconds = max(0.0, (now - build.accrued_until).total_seconds())
        build.cost_microusd += int((build.hourly_microusd or 0) * seconds / 3600)
        build.accrued_until = max(now, build.accrued_until)

    def _month_microusd(self, now: datetime) -> int:
        """This month's machines so far, and what the ones that run could still cost."""
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        spent = self.session.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(DefinitionBuild.cost_microusd), 0)).where(
                DefinitionBuild.auto,
                # One that is still open counts too, whenever it was opened.
                sa.or_(
                    DefinitionBuild.created_at >= month,
                    DefinitionBuild.finished_at >= month,
                    DefinitionBuild.finished_at.is_(None),
                ),
            )
        )
        running = self.session.scalars(
            sa.select(DefinitionBuild).where(
                DefinitionBuild.auto, DefinitionBuild.state == BUILD_WAITING, DefinitionBuild.builder_ref.is_not(None)
            )
        )
        return int(spent) + sum(
            _worst(build.hourly_microusd or 0, build.transfer_microusd_per_gb, build.expires_at - now)
            for build in running
        )

    # -- Watching

    def _watch(self, build_id, listed: dict[str, Instance]) -> None:
        """Whether an open build may go on, and its machine. No lock is held while the provider deletes one."""
        replace: list[tuple[str, bool]] = []

        def look(build: DefinitionBuild) -> None:
            now = self.clock()
            if (reason := self._may_not_go_on(build)) is not None:
                definition_build.fail(build, reason, builder=definition_build.ByHand(), now=now)
                starter = self.session.get(User, build.started_by_id)
                if build.definition.project.funding_hold is not None and starter is not None:
                    _want(build.definition, starter, now=now)  # again, once the hold is gone
                return
            if build.builder_ref is None:
                return  # `_rent` gets it one
            if build.expires_at <= now:
                definition_build.fail(build, definition_build.EXPIRED, builder=definition_build.ByHand(), now=now)
                return
            machine, came = listed.get(build.builder_ref), build.accrued_until is not None
            if machine is None:
                # Without `came`, the create never got there.
                self._lost(build, now) if came else self._forget_machine(build)
                return
            if not came:
                build.accrued_until = build.stage_at or now  # the create's answer was lost
            ended = machine.phase in (Phase.GONE, Phase.STOPPED)
            if ended or machine.no_capacity:
                why = machine.status_msg or machine.phase.value
                logger.info("krater.auto_build: the machine %s of build %s ended: %s", machine.id, build.id, why)
                if machine.phase is Phase.STOPPED and build.stage is None:
                    # It never ran Krater's script, so the build's page can't say why.
                    self.result.problems.append(f"the machine {machine.id} never started: {why}")
            if machine.no_capacity:
                _leave_out(build, now)
                replace.append((machine.id, False))
            elif machine.phase is Phase.GONE:
                replace.append((machine.id, came))
            elif build.stage in RETRY or machine.phase is Phase.STOPPED:
                replace.append((machine.id, True))
            elif now - (build.stage_at or now) > STAGES.get(build.stage, STAGES[None])[1]:
                logger.warning("krater.auto_build: build %s said nothing for too long at %s", build.id, build.stage)
                replace.append((machine.id, True))

        self._locked(build_id, look)
        for ref, lost in replace:
            if not self._destroy(ref):
                continue  # the build keeps it, and the next pass tries again

            def forget(build: DefinitionBuild, ref: str = ref, lost: bool = lost) -> None:
                if build.builder_ref == ref:
                    self._count(build, self.clock())
                    self._lost(build, self.clock()) if lost else self._forget_machine(build)

            self._locked(build_id, forget)

    def _may_not_go_on(self, build: DefinitionBuild) -> str | None:
        if not self.settings.compute_definition_files:
            return "Definition files were turned off."
        project = build.definition.project
        if project.funding_hold is not None:
            return "The project got a funding hold."
        if project.status not in LAUNCHABLE_STATUSES:
            return f"The project is {project.status.value.replace('_', ' ')}."
        return None

    def _lost(self, build: DefinitionBuild, now: datetime) -> None:
        why = RETRY.get(build.stage or "", _LOST)
        self._forget_machine(build)
        if build.attempt >= MAX_ATTEMPTS:
            definition_build.fail(
                build,
                f"Krater tried {MAX_ATTEMPTS} machines, and none finished the build. The last one: {why}",
                builder=definition_build.ByHand(),
                now=now,
            )
            return
        build.attempt += 1

    @staticmethod
    def _forget_machine(build: DefinitionBuild) -> None:
        """The build has no machine and no ticket."""
        build.builder_ref = build.ticket_hash = build.accrued_until = None
        build.hourly_microusd = build.transfer_microusd_per_gb = None
        build.stage = build.stage_at = None

    # -- Deleting

    def _sweep(self, listed: dict[str, Instance]) -> None:
        """Delete every machine that no open build is on."""
        kept = set(
            self.session.scalars(
                sa.select(DefinitionBuild.builder_ref).where(
                    DefinitionBuild.state == BUILD_WAITING, DefinitionBuild.builder_ref.is_not(None)
                )
            )
        )
        self.session.commit()
        for ref in sorted(set(listed) - kept - set(self.result.destroyed)):
            if owns(ref, self.machines.prefix):
                self._destroy(ref)

    def _destroy(self, ref: str) -> bool:
        try:
            self.machines.destroy(ref)
        except ProviderError as exc:
            self._problem(f"deleting the machine {ref}", exc)
            return False
        self.result.destroyed.append(ref)
        return True

    # -- Starting

    def _start_wanted(self) -> None:
        now = self.clock()
        due = self.session.scalars(
            sa.select(DefinitionFile.id)
            .where(
                DefinitionFile.build_wanted_at.is_not(None),
                sa.or_(DefinitionFile.build_checked_at.is_(None), DefinitionFile.build_checked_at <= now - WAIT_RETRY),
            )
            .order_by(DefinitionFile.build_wanted_at)
        ).all()
        self.session.commit()
        for definition_id in due:
            self._start_one(definition_id)

    def _start_one(self, definition_id) -> None:
        now = self.clock()
        definition = self.session.get(DefinitionFile, definition_id)
        wanted_by = self.session.get(User, definition.build_wanted_by_id) if definition.build_wanted_by_id else None
        wait = again = None
        try:
            if definition.state != DEFINITION_APPROVED or wanted_by is None:
                again = "Start the build again."
            elif definition.project.status not in LAUNCHABLE_STATUSES:
                if definition.project.status in BEFORE_APPROVAL:
                    wait = "It starts once the project's proposal is approved."
                else:
                    again = f"The project is {definition.project.status.value}, so it can't have a build."
            elif self._open_count() >= self.settings.compute_build_max_open:
                wait = "Other builds are running. It starts when one of them ends."
            elif self._month_microusd(now) >= self._limit_microusd:
                wait = _WAITS[OVER_LIMIT]
            else:
                wait = self._start(definition, wanted_by, now)
        except NotAllowed:  # also when Weave doesn't know them any more
            again = "The admin who wanted this build may not start it any more. Another admin has to."
        except VerificationRequired:
            wait = (
                "It starts once Weave says that everybody on the team is verified. The project's page shows who isn't."
            )
        except ValidationFailed:
            again = "Krater's rules of today refuse this file. Submit a corrected version."
        except (ClearanceCheckUnavailable, StorageError, WeaveUnavailableError):
            wait = "Krater couldn't reach Weave or its storage. It tries again."
        except InvalidState as exc:
            wait = exc.message
        if wait is None and again is None:
            return
        self.session.rollback()
        definition = self.session.get(DefinitionFile, definition_id)
        definition_build.lock_project(self.session, definition.project_id)
        self.session.refresh(definition, with_for_update=True)
        if definition.build_wanted_at is not None:  # else an admin took it back meanwhile
            if again is not None:
                unwant(definition, again)
            else:
                definition.build_wait, definition.build_checked_at = wait, now
        self.session.commit()

    def _start(self, definition: DefinitionFile, wanted_by: User, now: datetime) -> str | None:
        """Open the build as the admin who wanted it, if they still may. Returns why not."""
        actor = users.authorize(self.session, self.weave_client, wanted_by)
        build, _ = definition_build.start(
            self.session,
            actor,
            definition=definition,
            weave_client=self.weave_client,
            store=self.store,
            files=self.files,
            room=self.room,
            builder=definition_build.ByHand(),  # `_rent` makes the machine, once this is stored
            now=now,
        )
        if definition.build_wanted_at is None:  # read again under the lock: an admin took it back
            self.session.rollback()
            return None
        build.auto = True
        self._forget_machine(build)
        unwant(definition)
        self.session.commit()
        self.result.started += 1
        return None

    def _open_count(self) -> int:
        return self.session.scalar(
            sa.select(sa.func.count())
            .select_from(DefinitionBuild)
            .where(DefinitionBuild.auto, DefinitionBuild.state == BUILD_WAITING)
        )

    @property
    def _limit_microusd(self) -> int:
        return self.settings.compute_build_monthly_limit_cents * 10_000

    # -- Renting

    def _rent(self, build_id) -> None:
        """Get a machine for an open build that has none."""
        build = self.session.get(DefinitionBuild, build_id)
        if build is None or build.state != BUILD_WAITING or build.builder_ref is not None:
            self.session.commit()
            return
        try:
            offers = [
                offer
                for offer in self.machines.offers()
                if offer.hourly_microusd <= MAX_HOURLY_MICROUSD and not (offer.interruptible and build.attempt > 1)
            ]
        except ProviderError as exc:
            self._problem("searching for a machine", exc)
            self._locked(build_id, lambda build: self._no_machine(build, NO_MACHINE))
            return
        out = _left_out(build, self.clock())
        offers = [offer for offer in offers if offer.id not in out]
        for offer in offers[:MAX_CREATES]:
            if not self._try(build_id, offer):
                return
        self._locked(build_id, lambda build: self._no_machine(build, NO_MACHINE))

    def _no_machine(self, build: DefinitionBuild, why: str) -> None:
        if build.builder_ref is None:
            build.stage, build.expires_at = why, self.clock() + definition_build.TICKET_LIFE

    def _try(self, build_id, offer: BuildOffer) -> bool:
        """Rent `offer`. Whether to try another one."""
        ref = f"{self.machines.prefix}{build_id.hex[:12]}-{secrets.token_hex(4)}"
        ticket = secrets.token_urlsafe(32)
        rented = []

        def take(build: DefinitionBuild) -> None:
            now = self.clock()
            if build.builder_ref is not None:
                return
            life = definition_build.TICKET_LIFE
            worst = _worst(offer.hourly_microusd, offer.transfer_microusd_per_gb, life)
            if self._month_microusd(now) + worst > self._limit_microusd:
                self._no_machine(build, OVER_LIMIT)
                return
            build.builder_ref, build.ticket_hash = ref, definition_build.hash_ticket(ticket)
            build.offer, build.hourly_microusd = offer.id, offer.hourly_microusd
            build.transfer_microusd_per_gb = offer.transfer_microusd_per_gb
            build.expires_at, build.stage, build.stage_at = now + life, None, now
            rented.append(ref)

        # Stored first: whatever happens to the create, the next pass knows this name.
        self._locked(build_id, take)
        if not rented:
            return False
        base_url = (self.settings.compute_runner_url or self.settings.base_url).rstrip("/")
        try:
            self.machines.create(offer, ref, first_boot(ticket, base_url))
        except ProviderRequestFailedError as exc:
            if exc.may_have_happened:
                return False  # the next pass looks for it
            if exc.unavailable:
                self._locked(build_id, lambda build: self._refused(build, ref, unavailable=True))
                return True
            self._problem("renting a machine", exc)
            self._locked(build_id, lambda build: self._refused(build, ref, unavailable=False))
            return False
        except ProviderError as exc:
            self._problem("renting a machine", exc)
            return False  # the next pass looks for it
        self.result.rented.append(ref)

        def running(build: DefinitionBuild) -> None:
            if build.builder_ref == ref:
                build.accrued_until = self.clock()

        self._locked(build_id, running)
        return False

    def _refused(self, build: DefinitionBuild, ref: str, *, unavailable: bool) -> None:
        if build.builder_ref != ref:
            return
        if unavailable:
            _leave_out(build, self.clock())
            self._forget_machine(build)
        else:
            self._lost(build, self.clock())


def _worst(hourly_microusd: int, transfer_microusd_per_gb: int | None, left: timedelta) -> int:
    """What a machine could still cost: all the time its ticket has left, and one upload of the biggest SIF."""
    upload = definition_build.transfer_microusd(definition_build.MAX_SIF_BYTES, transfer_microusd_per_gb)
    return int(hourly_microusd * max(0.0, left.total_seconds()) / 3600) + upload


def _left_out(build: DefinitionBuild, now: datetime) -> set[str]:
    return {each["id"] for each in build.unavailable if now - datetime.fromisoformat(each["at"]) < UNAVAILABLE_WINDOW}


def _leave_out(build: DefinitionBuild, now: datetime) -> None:
    """The build's offer had no machine."""
    if build.offer is not None:
        out = _left_out(build, now)
        kept = [each for each in build.unavailable if each["id"] in out and each["id"] != build.offer]
        build.unavailable = [*kept, {"id": build.offer, "at": now.isoformat()}]


def run(
    session: Session,
    settings: Settings,
    machines: BuildMachines,
    *,
    weave_client: WeaveClient,
    store: ObjectStore,
    files: ObjectStore,
    room: Room,
    clock: Callable[[], datetime],
) -> Result:
    """One pass, under the worker task's lock. Commits as it goes. Raises `ProviderError` when it can't list the
    machines: then it changed nothing."""
    return _Pass(
        session, settings, machines, weave_client=weave_client, store=store, files=files, room=room, clock=clock
    ).run()


def machines_left(session: Session) -> int:
    """How many build machines may still cost money, as far as Krater knows without asking the provider."""
    return session.scalar(
        sa.select(sa.func.count())
        .select_from(DefinitionBuild)
        .where(
            DefinitionBuild.auto,
            sa.or_(
                DefinitionBuild.accrued_until.is_not(None),
                sa.and_(DefinitionBuild.state == BUILD_WAITING, DefinitionBuild.builder_ref.is_not(None)),
            ),
        )
    )


def not_set_up(session: Session) -> bool:
    """Tell the pages of wanted builds that this Krater has no build machines. Whether there are any. Commits."""
    waiting = session.scalars(sa.select(DefinitionFile).where(DefinitionFile.build_wanted_at.is_not(None))).all()
    for definition in waiting:
        definition.build_wait = "Krater's build machines aren't set up. An admin has to look at the worker's log."
        definition.build_checked_at = None
    session.commit()
    return bool(waiting)
