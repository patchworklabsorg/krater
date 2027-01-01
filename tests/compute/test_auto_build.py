"""Automatic builds of definition files (`krater.compute.auto_build`), with Azure's build machines on `FakeAzure`: when
one starts, that nothing is ever left to bill, and what a machine may say. The machine's own side, `build_machine.auto`,
is at the end."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from krater import providers
from krater.azure import builder as azure_builder
from krater.azure.builder import AzureBuildMachines
from krater.azure.fake import FakeAzure
from krater.compute import auto_build, build_machine, definition_build
from krater.config import Settings, get_settings
from krater.models import AuditEvent, DefinitionBuild, OpsAlert, ProjectStatus
from krater.models.definition_file import BUILD_FAILED, BUILD_READY, BUILD_UPLOADED, BUILD_WAITING
from krater.providers import ProviderError
from krater.services import definition_files, funding_holds
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.storage.fake import FakeObjectStore
from tests.compute.conftest import current_weave
from tests.compute.test_definition_build import SIF, TEXT, _room
from tests.compute.test_scheduler import NOW

PREFIX = "build-krater-test-"
MINUTE = timedelta(minutes=1)
HOLD = next(iter(funding_holds.LABELS))


@pytest.fixture(autouse=True)
def on(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "compute_mode", "off")
    monkeypatch.setattr(settings, "compute_providers", ["vast"])
    monkeypatch.setattr(settings, "compute_definition_files", True)
    monkeypatch.setattr(settings, "compute_definition_builder", "azure")


class World:
    """The worker's side: Azure, the storage and the clock."""

    def __init__(self, session) -> None:
        self.session = session
        self.azure = FakeAzure()
        self.machines = AzureBuildMachines(self.azure.client(), prefix=PREFIX)
        self.store = FakeObjectStore()
        self.now = NOW

    def run(self, minutes: float = 1, **settings) -> auto_build.Result:
        """A pass, `minutes` after the last."""
        self.now += timedelta(minutes=minutes)
        return auto_build.run(
            self.session,
            get_settings().model_copy(update={"base_url": "https://krater.example", **settings}),
            self.machines,
            weave_client=current_weave[0],
            store=self.store,
            files=self.store,
            room=_room(self.store),
            clock=lambda: self.now,
        )

    def refs(self) -> list[str]:
        """The machines that Azure still has anything of (a VM, a disk, an IP ...), once it has finished what it does
        and the build task's listings have cleaned up after destroyed ones."""
        for _ in range(4):
            self.azure.settle()
            self.machines.machines()  # the listing each build pass starts with
        self.azure.settle()
        return self.azure.left()

    def script(self, build) -> str:
        self.azure.settle()
        return base64.b64decode(self.azure.vm(build.builder_ref).custom_data).decode()

    def ticket(self, build) -> str:
        return re.search(r"KRATER_TICKET_END'\n(\S+)\n", self.script(build))[1]

    def says(self, build, **body) -> None:
        opened = definition_build.authenticate(self.session, self.ticket(build), now=self.now)
        auto_build.progress(self.session, opened, body, now=self.now)
        self.session.commit()

    def uploads(self, build, content: bytes = SIF) -> None:
        opened = definition_build.authenticate(self.session, self.ticket(build), now=self.now)
        definition_build.begin_upload(
            self.session, self.store, opened, len(content), files=self.store, room=_room(self.store), now=self.now
        )
        definition_build.complete(self.session, self.store, opened, ["etag"])
        self.store.put_bytes(definition_build.key_for(opened), content)
        self.session.commit()

    def checks(self) -> None:
        definition_build.check_next(self.session, self.store, definition_build.get_builder(), clock=lambda: self.now)


@pytest.fixture
def world(db_session) -> World:
    return World(db_session)


@pytest.fixture
def submitted(db_session, member, project):
    found = definition_files.submit(db_session, member, project=project, content=TEXT, now=NOW)
    db_session.commit()
    return found


def _decide(db_session, actor, definition, now=NOW) -> None:
    definition_files.decide(db_session, actor, definition=definition, approve=True, reason="ok", now=now)
    db_session.commit()


@pytest.fixture
def approved(db_session, admin, submitted):
    _decide(db_session, admin, submitted)
    return submitted


def _build(db_session, definition) -> DefinitionBuild:
    db_session.refresh(definition, ["builds"])
    return definition.builds[0]


def _started(db_session, world, definition) -> DefinitionBuild:
    world.run()
    build = _build(db_session, definition)
    assert build.builder_ref is not None, build.stage
    return build


# -- From the approval to the SIF -----------------------------------------------------------------------------------


def test_an_admins_approval_leads_to_a_ready_sif_with_no_other_step(db_session, admin, world, approved) -> None:
    assert approved.build_wanted_at == NOW and approved.build_wanted_by_id == admin.user.id

    result = world.run()

    build = _build(db_session, approved)
    assert (build.state, build.auto, build.attempt, build.started_by_id) == (BUILD_WAITING, True, 1, admin.user.id)
    assert (result.started, result.rented, result.problems) == (1, [build.builder_ref], [])
    assert approved.build_wanted_at is None and approved.build_wait is None
    assert auto_build.describe(build) == "Starting the machine."
    for stage, text in (("installing", "Installing Apptainer."), ("building", "Building.")):
        world.says(build, stage=stage)
        assert auto_build.describe(build) == text and build.stage_at == world.now
        world.run()
    world.uploads(build)
    assert build.state == BUILD_UPLOADED and auto_build.describe(build) is None

    world.run()  # the machine goes at once, not after the check
    assert world.refs() == []
    world.checks()
    assert build.state == BUILD_READY and build.cost_microusd > 0
    assert definition_files.runnable(db_session, approved.project) == [approved]
    world.run()
    assert build.accrued_until is None


def test_the_machine_is_empty_closed_and_cheap(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    world.azure.settle()

    vm = world.azure.vm(build.builder_ref)
    assert vm.spot and vm.size == "Standard_D8als_v6" and vm.disk_gb == 128
    put = next(r for r in world.azure.requests if r[0] == "PUT" and "/deployments/" in r[1])
    resources = put[3]["properties"]["template"]["resources"]
    assert "identity" not in resources[-1] and resources[0]["properties"] == {"securityRules": []}
    # Spot $0.059506, the 128 GB disk ($9.60 a month) and the address.
    assert build.hourly_microusd == pytest.approx(59_506 + 13_150 + 5_000, abs=5)


def test_the_ticket_is_in_the_script_alone(db_session, world, approved, caplog) -> None:
    build = _started(db_session, world, approved)
    ticket = world.ticket(build)

    assert build.ticket_hash == definition_build.hash_ticket(ticket)
    script = world.script(build)
    assert script.count(ticket) == 1 and ticket not in caplog.text
    # Not on a command line: the program gets the name of the file.
    assert "auto https://krater.example /root/krater-ticket" in script and script.index("umask 077") < 200


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh here")
def test_the_first_boots_script_is_valid_and_carries_the_program(tmp_path) -> None:
    script = auto_build.first_boot("t" * 43, "https://krater.example")
    path = tmp_path / "boot.sh"
    path.write_text(script, encoding="utf-8", newline="\n")
    done = subprocess.run([shutil.which("sh"), "-n", str(path)], capture_output=True, text=True, env=os.environ)
    assert done.returncode == 0, done.stderr
    program = script.split("KRATER_PROGRAM_END'\n")[1].split("KRATER_PROGRAM_END")[0]
    compile(program, "krater-build.py", "exec")
    assert script.rstrip().endswith("shutdown -h now")


# -- Who may start one, and when -------------------------------------------------------------------------------------


def test_another_reviewers_approval_waits_for_an_admin(db_session, admin, make_actor, world, submitted) -> None:
    reviewer = make_actor(groups={"ganymede:member", "ganymede:reviewer"})
    _decide(db_session, reviewer, submitted)
    assert submitted.build_wanted_at is None
    assert world.run().started == 0

    with pytest.raises(NotAllowed):
        auto_build.want(db_session, reviewer, definition=submitted, now=NOW)
    auto_build.want(db_session, admin, definition=submitted, now=NOW)
    with pytest.raises(InvalidState, match="already starts"):
        auto_build.want(db_session, admin, definition=submitted, now=NOW)

    assert world.run().started == 1
    actions = list(db_session.scalars(sa.select(AuditEvent.action)))
    assert auto_build.AUDIT_WANTED in actions and definition_build.AUDIT_STARTED in actions


def test_by_hand_nothing_starts_by_itself(db_session, admin, monkeypatch, world, submitted) -> None:
    monkeypatch.setattr(get_settings(), "compute_definition_builder", "by_hand")
    _decide(db_session, admin, submitted)

    assert submitted.build_wanted_at is None and not auto_build.on()
    with pytest.raises(InvalidState, match="right now"):
        auto_build.want(db_session, admin, definition=submitted, now=NOW)


def _waits(db_session, world, definition, text: str) -> None:
    result = world.run(6)
    db_session.refresh(definition)
    assert result.started == 0 and text in definition.build_wait, definition.build_wait
    assert definition.build_wanted_at is not None and world.azure.live() == []


def test_a_build_waits_for_each_gate_says_why_and_starts_when_it_opens(
    db_session, member, project, world, weave, approved
) -> None:
    project.status = ProjectStatus.PENDING_REVIEW
    db_session.commit()
    _waits(db_session, world, approved, "once the project's proposal is approved")
    project.status, project.funding_hold = ProjectStatus.APPROVED, HOLD
    db_session.commit()
    _waits(db_session, world, approved, funding_holds.FundingHeld(HOLD).message)
    project.funding_hold = None
    db_session.commit()
    weave.set_verification_status(member.user.weave_sub, "pending")
    _waits(db_session, world, approved, "everybody on the team is verified")
    assert member.name not in approved.build_wait and member.user.weave_sub not in approved.build_wait
    weave.set_verification_status(member.user.weave_sub, "verified")
    world.store.refuses_anonymous_reads = lambda key: False
    _waits(db_session, world, approved, "answers without a login")
    world.store.refuses_anonymous_reads = lambda key: True

    assert world.run(1).started == 0  # asked again every five minutes, not every one
    assert world.run(5).started == 1
    assert approved.build_wait is None


def test_a_build_nobody_may_start_any_more_is_dropped_with_the_reason(
    db_session, admin, project, world, weave, approved
) -> None:
    weave.set_roles(admin.user.weave_sub, ["member"])
    world.run()
    assert approved.build_wanted_at is None and "Another admin has to" in approved.build_wait

    weave.set_roles(admin.user.weave_sub, ["member", "admin"])
    auto_build.want(db_session, admin, definition=approved, now=NOW)
    project.status = ProjectStatus.COMPLETED
    db_session.commit()
    world.run()
    assert approved.build_wanted_at is None and "completed" in approved.build_wait
    assert world.azure.live() == []


def test_an_admin_can_take_a_waiting_build_back(db_session, admin, member, world, approved) -> None:
    with pytest.raises(NotAllowed):
        auto_build.stop_waiting(db_session, member, definition=approved)
    auto_build.stop_waiting(db_session, admin, definition=approved)
    with pytest.raises(InvalidState):
        auto_build.stop_waiting(db_session, admin, definition=approved)
    assert world.run().started == 0


def test_only_so_many_builds_run_at_once(db_session, admin, member, project, world) -> None:
    files = []
    for n in range(3):
        files.append(definition_files.submit(db_session, member, project=project, content=f"{TEXT}#{n}\n", now=NOW))
        _decide(db_session, admin, files[-1], NOW + timedelta(seconds=n))

    assert world.run().started == 2
    assert "Other builds are running" in files[2].build_wait
    world.uploads(_build(db_session, files[0]))
    assert world.run(6).started == 1


# -- No machine is left ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("failed", ["build", "firewall", "metadata"])
def test_after_a_failure(db_session, world, approved, failed) -> None:
    build = _started(db_session, world, approved)
    world.says(build, failed=failed)

    assert build.state == BUILD_FAILED and build.error == auto_build.FAILURES[failed] and build.ticket_hash is None
    world.run()
    assert world.refs() == [] and _build(db_session, approved) is build
    alert = db_session.get(OpsAlert, "build_machine_unsafe")
    assert (alert is not None and alert.opened_at is not None) == (failed in ("firewall", "metadata"))


def test_after_a_cancel_and_a_revoked_approval(db_session, admin, world, approved) -> None:
    build = _started(db_session, world, approved)
    definition_build.cancel(db_session, admin, build=build, builder=definition_build.get_builder(), now=world.now)
    db_session.commit()
    world.run()
    assert world.refs() == [] and build.state == BUILD_FAILED

    auto_build.want(db_session, admin, definition=approved, now=world.now)
    second = _started(db_session, world, approved)
    definition_files.revoke(db_session, admin, definition=approved, reason="no", now=world.now)
    db_session.commit()
    world.run()
    assert world.refs() == [] and second.state == BUILD_FAILED


def test_a_revoked_version_that_waited_never_starts(db_session, admin, world, approved) -> None:
    definition_files.revoke(db_session, admin, definition=approved, reason="no", now=NOW)
    db_session.commit()

    assert approved.build_wanted_at is None and world.run().started == 0


def test_after_a_timeout(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    for stage, minutes in (("installing", 20), ("fetching", 15), ("building", 190), ("uploading", 115)):
        world.says(build, stage=stage)
        world.run(minutes)
        assert build.state == BUILD_WAITING and build.attempt == 1, stage
    world.run(30)

    assert build.state == BUILD_FAILED and build.error == definition_build.EXPIRED
    assert world.refs() == []


def test_the_other_task_ends_a_build_whose_ticket_ran_out_but_not_one_that_waits_for_a_machine(
    db_session, world, approved
) -> None:
    build = _started(db_session, world, approved)
    late = world.now + timedelta(hours=7)
    ref, build.builder_ref = build.builder_ref, None
    db_session.commit()
    assert definition_build.end_expired(db_session, definition_build.get_builder(), now=late) == 0
    build.builder_ref = ref
    db_session.commit()
    assert definition_build.end_expired(db_session, definition_build.get_builder(), now=late) == 1
    assert build.error == definition_build.EXPIRED
    db_session.commit()
    world.run()
    assert world.refs() == []


def test_after_an_interruption_the_build_goes_on_a_machine_that_stays(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    world.says(build, stage="building")
    first, ticket = build.builder_ref, world.ticket(build)

    world.azure.evict(first)
    world.run()

    assert build.state == BUILD_WAITING and build.attempt == 2 and build.builder_ref != first
    assert world.refs() == [build.builder_ref]
    assert not world.azure.vm(build.builder_ref).spot
    assert auto_build.describe(build) == "Starting the machine. Machine 2 of at most 3."
    with pytest.raises(NotAllowed):  # the lost machine's ticket opens nothing
        definition_build.authenticate(db_session, ticket, now=world.now)
    world.uploads(build)
    world.checks()
    assert build.state == BUILD_READY


@pytest.mark.parametrize("how", ["says so", "says nothing", "shut down"])
def test_a_build_ends_after_three_lost_machines(db_session, world, approved, how) -> None:
    build = _started(db_session, world, approved)
    for attempt in (1, 2, 3):
        assert (build.state, build.attempt) == (BUILD_WAITING, attempt)
        world.azure.settle()
        if how == "says so":
            world.says(build, failed="install")
            assert "couldn't install Apptainer. Krater is about to rent another one" in auto_build.describe(build)
            world.run()
        elif how == "says nothing":
            world.run(19)
            assert build.attempt == attempt
            world.run(2)
        else:
            world.azure.set_power(build.builder_ref, "stopped")  # Azure still bills it
            world.run()

    assert build.state == BUILD_FAILED and build.error.startswith("Krater tried 3 machines")
    assert ("couldn't install Apptainer" in build.error) == (how == "says so")
    assert world.refs() == []


def test_a_stage_said_again_gets_no_more_time(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    world.says(build, stage="installing")
    for _ in range(4):
        world.run(9)
        world.says(build, stage="installing") if build.attempt == 1 else None

    assert build.attempt == 2


class _Killed(BaseException):
    """The worker dies here."""


@pytest.mark.parametrize("made", [False, True], ids=["before the create", "after it"])
def test_after_the_worker_dies_in_the_middle_of_a_create(db_session, world, approved, monkeypatch, made) -> None:
    create = world.machines.create

    def dies(*args):
        if made:
            create(*args)
        raise _Killed

    monkeypatch.setattr(world.machines, "create", dies)
    with pytest.raises(_Killed):
        world.run()
    db_session.rollback()
    monkeypatch.setattr(world.machines, "create", create)
    build = _build(db_session, approved)
    first = build.builder_ref
    assert first is not None and build.state == BUILD_WAITING

    world.run()

    # A machine that was made goes on, and counts from its create. One that wasn't costs the build no attempt.
    assert (build.builder_ref == first) is made and build.attempt == 1
    assert world.refs() == [build.builder_ref] and build.accrued_until is not None
    world.uploads(build)
    world.run()
    assert world.refs() == []


def test_a_lost_answer_never_makes_two_machines(db_session, world, approved, monkeypatch) -> None:
    create = world.machines.create

    def times_out(*args):
        create(*args)
        raise providers.ProviderUnavailableError("timed out")

    monkeypatch.setattr(world.machines, "create", times_out)
    result = world.run()
    monkeypatch.setattr(world.machines, "create", create)
    assert len(result.problems) == 1
    world.run()

    assert world.refs() == [_build(db_session, approved).builder_ref]


def test_a_build_in_the_jobs_subscription_gets_no_credential(db_session, world, approved, tmp_path, monkeypatch):
    """The real first boot's script and deployment, with the jobs' service principal shared with builds."""
    values = {
        "tenant_id": "tenant-7f3e9a",
        "client_id": "client-2b8d4c",
        "client_secret": "secret-9c1a5e",
        "subscription_id": "sub-4d6f0b",
    }
    keys = tmp_path / "jobs.json"
    keys.write_text(json.dumps(values))
    monkeypatch.setattr(get_settings(), "azure_credentials_file", str(keys))
    monkeypatch.setattr(get_settings(), "azure_builds_share_jobs_subscription", True)

    build = _started(db_session, world, approved)
    sent = world.script(build) + json.dumps([body for _, _, _, body in world.azure.requests])

    creds = world.azure.credentials
    for secret in (*values.values(), creds.client_secret, creds.client_id, creds.tenant_id):
        assert secret not in sent
    assert "identity" not in sent.lower()


def test_a_machine_krater_doesnt_know_goes_and_others_stay(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    world.azure.make_record(f"{PREFIX}0123456789ab-1")
    world.azure.make_record("build-another-krater-1")
    world.azure.make_record("krater-test-job-1")

    assert world.run().destroyed == [f"{PREFIX}0123456789ab-1"]
    assert world.refs() == sorted([build.builder_ref, "build-another-krater-1", "krater-test-job-1"])


def test_a_delete_that_fails_is_tried_again_and_the_build_waits_for_it(db_session, world, approved, monkeypatch):
    build = _started(db_session, world, approved)
    first = build.builder_ref
    world.says(build, failed="install")
    destroy = world.machines.destroy

    def fails(ref):
        raise providers.ProviderUnavailableError("no answer")

    monkeypatch.setattr(world.machines, "destroy", fails)
    result = world.run()
    assert build.builder_ref == first and "no answer" in result.problems[0]
    monkeypatch.setattr(world.machines, "destroy", destroy)
    world.run()

    assert build.attempt == 2 and world.refs() == [build.builder_ref]


def test_nothing_is_rented_while_krater_cant_see_its_machines(db_session, world, approved, monkeypatch) -> None:
    def fails():
        raise providers.ProviderUnavailableError("no answer")

    monkeypatch.setattr(world.machines, "machines", fails)
    with pytest.raises(ProviderError):
        world.run()
    assert world.azure.live() == [] and approved.build_wanted_at is not None


def test_a_funding_hold_ends_the_machine_and_the_build_starts_again_after_it(
    db_session, project, world, approved
) -> None:
    build = _started(db_session, world, approved)
    project.funding_hold = HOLD
    db_session.commit()

    world.run()
    assert build.state == BUILD_FAILED and "funding hold" in build.error and world.refs() == []
    project.funding_hold = None
    db_session.commit()
    world.run(6)
    assert _build(db_session, approved).state == BUILD_WAITING and _build(db_session, approved) is not build


def test_switched_off_what_runs_still_ends(db_session, world, approved, monkeypatch) -> None:
    build = _started(db_session, world, approved)
    monkeypatch.setattr(get_settings(), "compute_definition_files", False)

    world.run()

    assert build.state == BUILD_FAILED and world.refs() == []


# -- Machines that Azure doesn't have ------------------------------------------------------------------------------


def test_an_offer_without_a_machine_gives_way_to_the_next(db_session, world, approved) -> None:
    world.azure.refuse_next_deployment()
    build = _started(db_session, world, approved)

    assert build.attempt == 1 and [each["id"] for each in build.unavailable] == ["spot:Standard_D8als_v6@eastus2"]
    assert build.offer != "spot:Standard_D8als_v6@eastus2"
    assert world.refs() == [build.builder_ref]


def test_a_create_that_finds_no_capacity_later_costs_no_attempt(db_session, world, approved) -> None:
    world.azure.fail_next_deployment("AllocationFailed")
    build = _started(db_session, world, approved)
    first, offer = build.builder_ref, build.offer
    world.azure.settle()
    world.run()

    assert build.builder_ref != first and build.offer != offer and build.attempt == 1
    assert world.refs() == [build.builder_ref]


def test_a_quota_found_used_up_later_costs_no_attempt(db_session, world, approved) -> None:
    world.azure.fail_next_deployment("OperationNotAllowed", "Operation results in exceeding quota limits of Core.")
    build = _started(db_session, world, approved)
    first, offer = build.builder_ref, build.offer
    world.azure.settle()
    result = world.run()

    assert build.builder_ref != first and build.offer != offer and build.attempt == 1 and result.problems == []


def test_admins_hear_why_a_machine_never_started(db_session, world, approved, caplog) -> None:
    problems = []
    for _ in range(4):
        world.azure.fail_next_deployment("ImageNotFound", "The image isn't there.")
        problems += world.run().problems
        world.azure.settle()

    build = _build(db_session, approved)
    assert build.state == BUILD_FAILED and world.refs() == []
    assert len(problems) == 3 and all("never started" in each and "ImageNotFound" in each for each in problems)
    assert "The image isn't there" not in build.error


def test_with_no_machine_anywhere_the_build_waits_and_says_so(db_session, world, approved) -> None:
    for _ in range(20):  # more passes than there are offers
        world.azure.fail_next_deployment("AllocationFailed")
        world.run()
        world.azure.settle()
    build = _build(db_session, approved)
    assert build.state == BUILD_WAITING and build.attempt == 1 and build.builder_ref is None
    assert world.refs() == []
    assert auto_build.describe(build) == "No machine is free right now. Krater tries again every minute."
    assert build.ticket_hash is None

    world.azure._fail_deployment = None
    world.run(70)
    assert build.builder_ref is not None


def test_a_create_azure_refuses_for_good_ends_the_build_and_tells_admins(db_session, world, approved) -> None:
    problems = []
    for _ in range(3):
        world.azure.refuse_next_deployment("AuthorizationFailed", "no permission for that")
        problems += world.run().problems

    build = _build(db_session, approved)
    assert build.state == BUILD_FAILED and "no permission" not in build.error
    assert len(problems) == 3 and "AuthorizationFailed" in problems[0]


# -- What it costs ---------------------------------------------------------------------------------------------------


def test_the_cost_counts_every_machine_until_it_is_gone(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    first = build.hourly_microusd
    world.says(build, stage="building")
    for _ in range(6):
        world.run(10)
    assert build.cost_microusd == pytest.approx(first, abs=6)
    world.azure.evict(build.builder_ref)
    world.run(10)
    assert build.cost_microusd == pytest.approx(first * 7 / 6, abs=8)
    second = build.hourly_microusd
    assert second > 3 * first  # on demand

    world.says(build, failed="build")
    world.run(10)
    assert build.cost_microusd == pytest.approx(first * 7 / 6 + second / 6, abs=10)
    total = build.cost_microusd
    world.run(10)
    world.run(10)
    assert build.cost_microusd <= total + second / 6 + 1 and build.accrued_until is None


def test_each_upload_costs_its_transfer(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    before = build.cost_microusd
    opened = definition_build.authenticate(db_session, world.ticket(build), now=world.now)
    for _ in range(2):  # the second one after a connection that broke
        definition_build.begin_upload(
            db_session, world.store, opened, 10 * 10**9, files=world.store, room=_room(world.store), now=world.now
        )
    db_session.commit()

    assert build.cost_microusd - before == 2 * 870_000  # $0.087 a GB


def test_a_build_by_hand_costs_krater_nothing(db_session) -> None:
    assert definition_build.transfer_microusd(10**9, None) == 0
    assert definition_build.transfer_microusd(1, 87_000) == 1


def test_the_monthly_limit_holds_new_builds_and_new_machines(db_session, admin, world, approved) -> None:
    # A Spot machine for 6 hours could cost $0.47, and the upload of 20 GiB $1.87.
    world.run(compute_build_monthly_limit_cents=230)
    build = _build(db_session, approved)
    assert build.builder_ref is None and "This month's limit" in auto_build.describe(build)
    assert world.azure.live() == []

    world.run(compute_build_monthly_limit_cents=240)
    assert build.builder_ref is not None
    world.azure.settle()
    # The next one, on demand, could cost $2.04 and the upload.
    world.azure.evict(build.builder_ref)
    world.run(compute_build_monthly_limit_cents=240)
    assert build.builder_ref is None and build.attempt == 2 and "limit" in auto_build.describe(build)
    assert world.refs() == []

    definition_build.cancel(db_session, admin, build=build, builder=definition_build.get_builder(), now=world.now)
    build.cost_microusd = 20_000_000
    auto_build.want(db_session, admin, definition=approved, now=world.now)
    db_session.commit()
    assert world.run().started == 0 and "This month's limit" in approved.build_wait
    world.now = datetime(2026, 11, 2, tzinfo=NOW.tzinfo)
    assert world.run(6).started == 1


def test_an_open_build_of_last_month_still_counts_towards_the_limit(db_session, world, approved) -> None:
    world.run(compute_build_monthly_limit_cents=0)
    assert approved.build_wanted_at is not None  # nothing starts at a limit of zero
    world.run(6)
    build = _build(db_session, approved)
    world.azure.settle()
    world.azure.evict(build.builder_ref)
    world.run(compute_build_monthly_limit_cents=240)
    assert build.builder_ref is None and build.finished_at is None  # it waits for the limit
    build.cost_microusd = 1_000_000
    db_session.commit()

    world.now = datetime(2026, 11, 2, tzinfo=NOW.tzinfo)
    world.run(compute_build_monthly_limit_cents=440)
    assert build.builder_ref is None and "limit" in auto_build.describe(build)
    world.run(compute_build_monthly_limit_cents=520)
    assert build.builder_ref is not None


# -- What a machine may say ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [{}, {"stage": "<b>"}, {"failed": "because"}, {"stage": ["building"]}, {"failed": {}}])
def test_a_machine_can_say_only_what_krater_knows(db_session, world, approved, body) -> None:
    build = _started(db_session, world, approved)

    with pytest.raises(ValidationFailed):
        auto_build.progress(db_session, build, body, now=world.now)
    assert build.stage is None and build.state == BUILD_WAITING


def test_a_build_by_hand_reports_nothing(db_session, world, approved) -> None:
    build = _started(db_session, world, approved)
    build.auto = False
    with pytest.raises(ValidationFailed):
        auto_build.progress(db_session, build, {"failed": "build"}, now=world.now)
    assert auto_build.describe(build) is None


# -- Where the machines come from --------------------------------------------------------------------------------------


KEYS = '{"tenant_id": "t", "client_id": "c", "client_secret": "s", "subscription_id": "%s"}'


def test_builds_need_a_subscription_of_their_own(tmp_path, caplog) -> None:
    jobs, builds = tmp_path / "jobs.json", tmp_path / "builds.json"
    jobs.write_text(KEYS % "SUB-1")
    builds.write_text(KEYS % "sub-1")
    settings = Settings(
        azure_mode="live",
        azure_credentials_file=str(jobs),
        azure_build_credentials_file=str(builds),
        compute_definition_builder="azure",
        compute_label_prefix="krater-prod-",
        azure_resource_group="rg-ganymede-prod",
        azure_regions="eastus2",
        azure_build_regions="westus3",
    )
    assert providers.build_machines(settings) is None

    builds.write_text(KEYS % "sub-2")
    machines = providers.build_machines(settings)
    assert machines is providers.build_machines(settings)
    assert machines.prefix == "build-krater-prod-" and "westus3" in repr(machines)
    # What is left there still goes once Krater builds by hand again.
    assert providers.build_machines(settings.model_copy(update={"compute_definition_builder": "by_hand"}))
    assert providers.build_machines(settings.model_copy(update={"azure_build_credentials_file": ""})) is None
    # The jobs' resource group, unless builds have one of their own; with none at all, no builds.
    assert machines._client.resource_group == "rg-ganymede-prod"
    own = settings.model_copy(update={"azure_build_resource_group": "rg-builds"})
    assert providers.build_machines(own)._client.resource_group == "rg-builds"
    assert providers.build_machines(settings.model_copy(update={"azure_resource_group": ""})) is None


def test_the_fake_builds_only_where_it_may(monkeypatch) -> None:
    monkeypatch.setattr(azure_builder, "_cached", None)
    settings = Settings(compute_definition_builder="azure")
    assert providers.build_machines(settings) is providers.build_machines(settings) is not None
    assert providers.build_machines(Settings()) is None
    object.__setattr__(settings, "env", "production")
    assert providers.build_machines(settings) is None


def test_without_build_machines_the_page_says_so(db_session, approved) -> None:
    assert auto_build.not_set_up(db_session)
    assert "aren't set up" in approved.build_wait and approved.build_wanted_at is not None


# -- The machine's own side: `build_machine.auto` --------------------------------------------------------------------


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """The script on a machine where every step works. `said` is what Krater hears; `fail` makes a step fail."""

    class Machine:
        def __init__(self) -> None:
            self.said: list[dict] = []
            self.steps: list[str] = []
            self.fail: dict[str, list[Exception]] = {}
            self.refuse_after: int | None = None
            self.ticket = tmp_path / "krater-ticket"
            self.ticket.write_text("the-ticket\n")

        def run(self) -> int:
            return build_machine.main(["auto", "https://krater.example/", str(self.ticket)])

    found = Machine()

    def step(name, answer=None):
        def act(*args, **kwargs):
            if kwargs.get("ticket") or name == "fetch":
                assert "the-ticket" in (*args, *kwargs.values())
            found.steps.append(name)
            if found.fail.get(name):
                raise found.fail[name].pop(0)
            return answer

        return act

    def call(url, ticket, body=None):
        assert (url, ticket) == ("https://krater.example/build/v1/progress", "the-ticket")
        if found.refuse_after is not None and len(found.said) >= found.refuse_after:
            raise build_machine.Stop("Krater answered 403.", status=403)
        found.said.append(body)
        return {"ok": True}

    unlink = os.unlink

    def only_here(path, **kwargs) -> None:
        assert Path(path).is_relative_to(tmp_path), f"the script would delete {path}"
        unlink(path, **kwargs)

    # The script deletes files of the machine it runs on. Here that is the machine that runs the tests.
    monkeypatch.setattr(build_machine, "SCRIPT_COPIES", ())
    monkeypatch.setattr(build_machine.os, "unlink", only_here)
    monkeypatch.setattr(build_machine.os, "umask", lambda mask: 0)
    for name in ("prepare", "fetch", "build", "upload", "check_network"):
        monkeypatch.setattr(build_machine, name, step(name))
    monkeypatch.setattr(build_machine, "block_private_networks", step("block", "rules"))
    monkeypatch.setattr(build_machine, "call", call)
    monkeypatch.setattr(build_machine.shutil, "copyfile", lambda *args: None)
    # The script's own `time`, not everyone's: a thread that another test left running sleeps too.
    clock = SimpleNamespace(**{**vars(time), "sleep": lambda seconds: found.steps.append(f"sleep {seconds}")})
    monkeypatch.setattr(build_machine, "time", clock)
    return found


def test_the_whole_build_runs_without_a_person(machine) -> None:
    assert machine.run() == 0
    assert machine.said == [{"stage": each} for each in ("installing", "fetching", "building", "uploading")]
    # The network is checked after the build, before anything is uploaded.
    assert machine.steps == ["prepare", "block", "fetch", "build", "check_network", "check_network", "upload"]
    assert set(auto_build.STAGES) - {None} == {each["stage"] for each in machine.said}


def test_every_copy_of_the_ticket_is_gone_before_the_build(machine, monkeypatch, tmp_path) -> None:
    copy = tmp_path / "user-data.txt"
    copy.write_text("the-ticket")
    monkeypatch.setattr(build_machine, "SCRIPT_COPIES", (str(tmp_path / "user-*"), str(tmp_path / "none")))

    masks = []

    def build(*args):
        assert not copy.exists() and not machine.ticket.exists()
        assert masks == [0o022]  # else the build's user can't read the definition file (seen in a real run)

    monkeypatch.setattr(build_machine.os, "umask", masks.append)
    monkeypatch.setattr(build_machine, "build", build)
    assert machine.run() == 0


@pytest.mark.parametrize(
    ("step", "error", "said"),
    [
        ("prepare", urllib.error.URLError("no"), "install"),
        ("prepare", subprocess.CalledProcessError(100, ["apt-get"]), "install"),
        ("block", build_machine.Stop("x", code="metadata"), "metadata"),
        ("fetch", build_machine.Stop("x"), "fetch"),
        ("fetch", build_machine.Stop("x", status=422), "refused"),
        ("build", build_machine.Stop("x"), "build"),
        ("build", build_machine.Stop("x", code="too_long"), "too_long"),
        ("build", build_machine.Stop("x", code="disk_full"), "disk_full"),
        ("check_network", build_machine.Stop("x", code="firewall"), "firewall"),
        ("upload", build_machine.Stop("x", status=422), "refused"),
    ],
)
def test_each_failure_has_a_word_krater_knows(machine, step, error, said) -> None:
    machine.fail[step] = [error]

    assert machine.run() == 1
    assert machine.said[-1] == {"failed": said} and said in {**auto_build.FAILURES, **auto_build.RETRY}
    assert machine.steps[-1] == step


def test_an_upload_is_tried_again_with_the_network_checked_each_time(machine) -> None:
    machine.fail["upload"] = [build_machine.Stop("Storage didn't take a part.")] * 2
    assert machine.run() == 0
    assert machine.steps[4:] == [
        *("check_network", "check_network", "upload", "sleep 60"),
        *("check_network", "upload", "sleep 120", "check_network", "upload"),
    ]

    machine.ticket.write_text("the-ticket")
    machine.fail["upload"] = [build_machine.Stop("Storage didn't take a part.")] * 5
    assert machine.run() == 1 and machine.said[-1] == {"failed": "upload"}


def test_a_refused_ticket_stops_the_build(machine) -> None:
    machine.refuse_after = 2  # cancelled after "fetching"

    assert machine.run() == 1
    assert "build" not in machine.steps and len(machine.said) == 2


def test_krater_that_doesnt_answer_stops_nothing(machine, monkeypatch) -> None:
    def call(url, ticket, body=None):
        raise build_machine.Stop("Krater didn't answer (TimeoutError).")

    monkeypatch.setattr(build_machine, "call", call)
    assert machine.run() == 0
