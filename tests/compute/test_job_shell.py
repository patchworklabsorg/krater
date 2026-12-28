"""A shell in a running job (`krater.compute.job_shell`): who may open one, on what, for how long, and what is kept."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import job_shell, runner_api
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeEvent,
    ComputeInstance,
    ComputeJobState,
    ComputeProviderSettings,
    ComputeShellSession,
    PartnerMachine,
    ProjectComputeSettings,
    UserSshKey,
)
from krater.partner import shells, sites
from krater.services import compute_jobs, provider_settings
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.weave import WeaveUnavailableError
from tests.compute.conftest import current_weave
from tests.compute.test_partner_provider import NOW, _job, _run
from tests.compute.test_partner_provider import partner as partner_fixture
from tests.compute.test_scheduler import _instance
from tests.partner.support import make_client, make_sites, poll, report

partner = partner_fixture

HOST_KEY = "ssh-ed25519 " + "A" * 68
READY = {"shell": {"ready": True, "host_key": HOST_KEY}}
MINUTE = timedelta(minutes=1)


def _key(db_session, actor: Actor, letter: str) -> None:
    key = UserSshKey(
        user_id=actor.user.id,
        name=letter,
        key_type="ssh-ed25519",
        key_base64=letter * 8,
        fingerprint=f"SHA256:{letter}",
    )
    db_session.add(key)
    db_session.flush()


@pytest.fixture
def on(db_session, partner, project, member, admin, monkeypatch):
    """Shells on: the provider and the partner's agreement. A project needs nothing."""
    _, clock, _ = partner
    agreed = make_sites(shells=True)
    monkeypatch.setattr(shells, "current", lambda _: agreed)
    row = db_session.get(ComputeProviderSettings, "partner") or ComputeProviderSettings(provider="partner")
    row.shells = True
    db_session.add(row)
    db_session.flush()
    _key(db_session, member, "m")
    _key(db_session, admin, "a")
    return agreed, clock, make_client(db_session, agreed, clock)


@pytest.fixture
def running(db_session, member, project, on):
    """A job that runs on a machine that passed the test, and its machine's row."""
    agreed, _, client = on
    poll(db_session, agreed, NOW, shell_proven=True)
    job = _job(db_session, member, project, max_runtime_minutes=60)
    _run(db_session, client, NOW)
    first = poll(db_session, agreed, NOW + timedelta(seconds=30), shell_proven=True)
    poll(db_session, agreed, NOW + timedelta(seconds=40), jobs=report(first, "running"), shell_proven=True)
    _run(db_session, client, NOW + MINUTE)
    instance = _instance(db_session, job)
    info = runner_api.start(db_session, instance, now=NOW + MINUTE, settings=get_settings())
    assert info.wire()["shell"] == {"offered": True} and info.heartbeat_seconds == 60
    _run(db_session, client, NOW + MINUTE)
    assert job.state is ComputeJobState.RUNNING
    runner_api.heartbeat(db_session, instance, READY, now=NOW + MINUTE)
    return job, instance


T = NOW + 2 * MINUTE


def _open(db_session, actor, job, now=T, **more):
    return job_shell.open_shell(db_session, actor, job, now=now, **more)


def _beat(db_session, instance, now=T):
    return runner_api.heartbeat(db_session, instance, READY, now=now).shell["session"]


def _connect(db_session, opened, instance, now=T) -> dict:
    session = _beat(db_session, instance, now)
    member = job_shell.accept(db_session, opened.ticket, "member", now=now)
    runner = job_shell.accept(db_session, session["ticket"], "runner", now=now)
    assert member["session"] == runner["session"] == session["id"] == str(opened.row.id)
    return session


def _demote(actor: Actor) -> Actor:
    return Actor(user=actor.user, groups=frozenset({GROUP_MEMBER}))


# -- The switches ----------------------------------------------------------------------------------------------------


def _state(db_session, instance, what: str, monkeypatch) -> None:
    match what:
        case "old agent":
            db_session.scalars(sa.select(PartnerMachine)).one().shell_proven = None
        case "not passed":
            db_session.scalars(sa.select(PartnerMachine)).one().shell_proven = False
        case "provider":
            db_session.get(ComputeProviderSettings, "partner").shells = False
        case "project":
            db_session.merge(ProjectComputeSettings(project_id=instance.job.project_id, shells=False))
        case "site":
            monkeypatch.setattr(shells, "current", lambda _: make_sites())
    db_session.flush()


@pytest.mark.parametrize(
    ("what", "says"),
    [
        ("old agent", "The machine's agent, Krater's program there, is too old for a shell."),
        ("not passed", "The machine hasn't passed its safety test for shells, so this job has none."),
        ("provider", "Shells are off there."),
        ("project", "An admin stopped shells for this project."),
        ("site", "Jobs have no shell on this machine."),
    ],
)
def test_a_job_starts_as_before_where_it_cannot_have_a_shell(
    db_session, member, running, monkeypatch, what, says
) -> None:
    job, instance = running
    _state(db_session, instance, what, monkeypatch)
    info = runner_api.start(db_session, instance, now=T, settings=get_settings())
    assert "shell" not in info.wire() and info.heartbeat_seconds == 60 and not instance.shell_offered
    assert runner_api.heartbeat(db_session, instance, READY, now=T).shell is None
    assert "shell" not in instance.last_heartbeat
    with pytest.raises(InvalidState) as refused:
        _open(db_session, member, job)
    assert refused.value.message == says


def test_an_old_agent_is_the_reason_whatever_else_is_off(db_session, member, running, monkeypatch) -> None:
    job, instance = running
    for what in ("old agent", "provider", "project", "site"):
        _state(db_session, instance, what, monkeypatch)
    assert "too old for a shell" in job_shell.why_not_now(db_session, job, now=T)


def test_what_comes_after_the_start_is_too_late(db_session, member, running) -> None:
    """The sandbox was made without a shell, and the machine passed the test or shells came on after that."""
    job, instance = running
    instance.shell_offered = False
    with pytest.raises(InvalidState, match="started before it could have a shell"):
        _open(db_session, member, job)
    assert runner_api.heartbeat(db_session, instance, READY, now=T).shell is None


def test_every_project_has_them_until_an_admin_stops_it(db_session, member, admin, project) -> None:
    assert job_shell.allowed(db_session, project.id)
    # Also one whose row holds other settings.
    db_session.merge(ProjectComputeSettings(project_id=project.id))
    db_session.flush()
    assert job_shell.allowed(db_session, project.id)
    with pytest.raises(NotAllowed):
        job_shell.allow(db_session, member, project, False, reason="please")
    with pytest.raises(ValidationFailed):
        job_shell.allow(db_session, admin, project, False, reason=" ")
    lead = Actor(user=member.user, groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))
    job_shell.allow(db_session, lead, project, False, reason="Not here.")
    assert not job_shell.allowed(db_session, project.id)
    with pytest.raises(NotAllowed, match="isn't on the project's team"):
        job_shell.allow(db_session, lead, project, True, reason="Mine.")
    job_shell.allow(db_session, admin, project, True, reason="They debug a crash.")
    assert job_shell.allowed(db_session, project.id)
    actions = sa.select(AuditEvent.action, AuditEvent.reason).where(AuditEvent.action.like("compute_shells_%"))
    assert set(db_session.execute(actions).all()) == {
        ("compute_shells_stopped", "Not here."),
        ("compute_shells_allowed", "They debug a crash."),
    }


def test_admins_set_the_limits_and_only_where_jobs_can_have_a_shell(db_session, admin) -> None:
    def update(provider, **more):
        provider_settings.update(
            db_session,
            admin,
            provider,
            price_multiplier_bp=10_000,
            transfer_cap_microusd_per_gb=None,
            reason="Try it.",
            **more,
        )

    assert job_shell.limits(db_session, "partner") == job_shell.Limits(60, 10, 1024)
    update("partner", shells=True, shell_limits={"shell_minutes": 30, "shell_idle_minutes": 5})
    assert job_shell.on_for(db_session, "partner")
    assert job_shell.limits(db_session, "partner") == job_shell.Limits(30, 5, 1024)
    with pytest.raises(ValidationFailed) as refused:
        update("partner", shell_limits={"shell_minutes": 0, "shell_max_mb": 10**9})
    assert set(refused.value.errors) == {"shell_minutes", "shell_max_mb"}
    with pytest.raises(ValidationFailed) as refused:
        update("vast", shells=True)
    assert "can't have a shell" in refused.value.errors["shells"]


def test_a_shell_does_not_change_how_long_a_job_may_run(db_session, member, running) -> None:
    job, _ = running
    _open(db_session, member, job)
    compute_jobs.change_limits(db_session, member, job=job, now=T, max_runtime_minutes=20 * 60)
    assert job.max_runtime_minutes == 20 * 60


# -- Where a job runs ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("site", "said"), [(False, {}), (True, {}), (True, {"shell_proven": False})])
def test_no_job_waits_for_a_machine_that_can_have_shells(db_session, member, project, on, partner, site, said) -> None:
    """All machines have an older agent for a while: jobs start there as they always did."""
    _, clock, _ = partner
    used = make_sites(shells=site)
    client = make_client(db_session, used, clock)
    poll(db_session, used, NOW, **said)
    job = _job(db_session, member, project, max_runtime_minutes=60)
    _run(db_session, client, NOW)
    assert job.state is ComputeJobState.STARTING


def test_an_agent_that_says_nothing_about_shells_is_too_old(db_session, partner) -> None:
    used, _, _ = partner
    poll(db_session, used, NOW, shell_proven=True)
    machine = db_session.scalars(sa.select(PartnerMachine)).one()
    assert machine.shell_proven is True
    poll(db_session, used, NOW + MINUTE, shell_proven="yes")
    assert machine.shell_proven is False
    poll(db_session, used, NOW + 2 * MINUTE)
    assert machine.shell_proven is None


def test_the_sites_file_has_the_agreement() -> None:
    assert not make_sites().sites[0].shells
    assert make_sites(shells=True).sites[0].shells
    with pytest.raises(sites.SitesError, match="shells must be true or false"):
        make_sites(shells="yes")


# -- Who may open one ------------------------------------------------------------------------------------------------


def test_the_member_opens_one_and_both_sides_meet(db_session, member, running) -> None:
    job, instance = running
    opened = _open(db_session, member, job)
    assert opened.host_key == HOST_KEY and not opened.row.as_admin
    assert opened.row.ends_at == T + timedelta(minutes=60)
    session = _connect(db_session, opened, instance)
    assert session["keys"] == ["ssh-ed25519 mmmmmmmm"]
    assert (session["ends_in"], session["idle_seconds"], session["max_bytes"]) == (3600, 600, 1024**3)
    assert opened.row.connected
    # Named again without a ticket: the runner has it already.
    assert _beat(db_session, instance, T + MINUTE)["ticket"] == ""
    hashes = {opened.row.member_ticket_hash, opened.row.runner_ticket_hash}
    assert hashes == {None}


def test_nobody_else_can_not_even_the_team(db_session, member, make_actor, admin, project, running) -> None:
    job, _ = running
    for actor in (make_actor(groups=frozenset({GROUP_MEMBER})), _demote(admin)):
        with pytest.raises(NotAllowed):
            _open(db_session, actor, job)
    # One who left the team can't either, though the job is still theirs.
    project.submitter_id = make_actor(groups=frozenset({GROUP_MEMBER})).user.id
    db_session.flush()
    with pytest.raises(NotAllowed):
        _open(db_session, member, job)


def test_an_admin_gives_a_reason_and_the_team_sees_it(db_session, admin, running) -> None:
    job, _ = running
    with pytest.raises(ValidationFailed) as refused:
        _open(db_session, admin, job)
    assert refused.value.errors["reason"] == job_shell.NO_REASON
    opened = _open(db_session, admin, job, reason="The job hangs.")
    assert opened.row.as_admin and opened.row.key_fingerprints == ["SHA256:a"]
    [event] = db_session.scalars(sa.select(ComputeEvent).where(ComputeEvent.kind == "shell_opened"))
    assert event.message == "An admin opened a shell. The reason: The job hangs."
    [audited] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == job_shell.AUDIT_OPENED))
    assert (audited.actor_id, audited.reason) == (admin.user.id, "The job hangs.")
    assert audited.project_id == job.project_id and audited.payload["as_admin"] is True
    assert opened.ticket not in str(audited.payload) + event.message


def test_one_at_a_time_and_the_same_person_takes_over_their_own(db_session, member, admin, running) -> None:
    job, instance = running
    first = _open(db_session, member, job)
    with pytest.raises(InvalidState, match="one at a time"):
        _open(db_session, admin, job, reason="Look.")
    second = _open(db_session, member, job)
    assert first.row.end_reason == "replaced"
    with pytest.raises(NotAllowed):
        job_shell.accept(db_session, first.ticket, "member", now=T)
    assert _beat(db_session, instance)["id"] == str(second.row.id)


def test_not_without_a_key_or_before_it_is_ready(db_session, member, running) -> None:
    job, instance = running
    with pytest.raises(InvalidState, match="isn't ready"):
        _open(db_session, member, job, now=T + 5 * MINUTE)  # no heartbeat for a while
    for said in ({}, {"shell": {"ready": False, "host_key": HOST_KEY}}, {"shell": {"ready": True, "host_key": "x\ny"}}):
        runner_api.heartbeat(db_session, instance, said, now=T)
        with pytest.raises(InvalidState, match="isn't ready"):
            _open(db_session, member, job)
    runner_api.heartbeat(db_session, instance, READY, now=T)
    db_session.execute(sa.delete(UserSshKey))
    with pytest.raises(InvalidState, match="Add your SSH public key"):
        _open(db_session, member, job)


# -- Tickets ---------------------------------------------------------------------------------------------------------


def test_a_ticket_works_once_for_its_own_side_and_not_for_long(db_session, member, running) -> None:
    job, instance = running
    opened = _open(db_session, member, job)
    runners = _beat(db_session, instance)["ticket"]
    for ticket, side in (
        (opened.ticket, "runner"),
        (runners, "member"),
        ("", "member"),
        ("x", "member"),
        (runners, "x"),
    ):
        with pytest.raises(NotAllowed):
            job_shell.accept(db_session, ticket, side, now=T)
    with pytest.raises(NotAllowed):
        job_shell.accept(db_session, opened.ticket, "member", now=T + job_shell.TICKET_LIFE)
    job_shell.accept(db_session, opened.ticket, "member", now=T)
    with pytest.raises(NotAllowed):
        job_shell.accept(db_session, opened.ticket, "member", now=T)
    newer = _beat(db_session, instance)["ticket"]  # the last answer may have been lost
    with pytest.raises(NotAllowed):
        job_shell.accept(db_session, runners, "runner", now=T)
    job_shell.accept(db_session, newer, "runner", now=T)


# -- The end ---------------------------------------------------------------------------------------------------------


def _over(db_session, instance, row, reason, now=T + MINUTE) -> None:
    assert _beat(db_session, instance, now) is None
    assert row.end_reason == reason and row.ended_at == now
    kinds = list(db_session.scalars(sa.select(ComputeEvent.kind).where(ComputeEvent.kind.like("shell_%"))))
    assert sorted(kinds) == ["shell_ended", "shell_opened"]
    assert db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == job_shell.AUDIT_ENDED)).one()


@pytest.mark.parametrize("what", ["team", "project", "provider", "site", "key", "weave"])
def test_who_loses_access_loses_the_session(db_session, member, make_actor, running, monkeypatch, what) -> None:
    job, instance = running
    opened = _open(db_session, member, job)
    _connect(db_session, opened, instance)
    now = T + MINUTE
    match what:
        case "team":
            job.project.submitter_id = make_actor(groups=frozenset({GROUP_MEMBER})).user.id
        case "project":
            db_session.merge(ProjectComputeSettings(project_id=job.project_id, shells=False))
        case "provider":
            db_session.get(ComputeProviderSettings, "partner").shells = False
        case "site":
            monkeypatch.setattr(shells, "current", lambda _: make_sites())
        case "key":
            db_session.execute(sa.delete(UserSshKey).where(UserSshKey.user_id == member.user.id))
        case "weave":  # nobody could ask it for too long
            now = T + job_shell.CHECK_LIMIT
    db_session.flush()
    _over(db_session, instance, opened.row, "revoked", now)


def test_it_ends_on_time_with_the_job_and_when_nobody_came(db_session, member, running) -> None:
    job, instance = running
    late = _open(db_session, member, job)
    assert _beat(db_session, instance, T + job_shell.JOIN_LIMIT) is None
    assert late.row.end_reason == "failed"

    opened = _open(db_session, member, job)
    _connect(db_session, opened, instance)
    opened.row.checked_at = opened.row.ends_at
    assert _beat(db_session, instance, opened.row.ends_at) is None and opened.row.end_reason == "time"

    third = _open(db_session, member, job)
    _connect(db_session, third, instance)
    compute_jobs.cancel_job(db_session, member, job=job, now=T)
    reply = runner_api.heartbeat(db_session, instance, READY, now=T)
    assert reply.stop and reply.shell == {"session": None} and third.row.end_reason == "job_ended"


def test_a_runner_that_starts_again_has_no_session(db_session, member, running) -> None:
    job, instance = running
    opened = _open(db_session, member, job)
    _connect(db_session, opened, instance)
    runner_api.start(db_session, instance, now=T + MINUTE, settings=get_settings())
    assert opened.row.end_reason == "job_ended"


def test_the_runner_says_how_it_ended(db_session, member, running) -> None:
    job, instance = running
    opened = _open(db_session, member, job)
    _connect(db_session, opened, instance)
    said = {"session": str(opened.row.id), "reason": "idle", "bytes_in": 10, "bytes_out": 2000}
    job_shell.ended(db_session, instance, said, now=T + MINUTE)
    row = opened.row
    assert (row.end_reason, row.bytes_in, row.bytes_out) == ("idle", 10, 2000)
    job_shell.ended(db_session, instance, {**said, "reason": "time", "bytes_in": 99}, now=T + 2 * MINUTE)  # sent twice
    assert (row.end_reason, row.bytes_in, row.ended_at) == ("idle", 10, T + MINUTE)

    other = _open(db_session, member, job)
    odd = {"session": str(other.row.id), "reason": "<b>", "bytes_in": -1, "bytes_out": True}
    job_shell.ended(db_session, instance, odd, now=T)
    assert (other.row.end_reason, other.row.bytes_in, other.row.bytes_out) == ("lost", None, None)
    with pytest.raises(NotAllowed):
        job_shell.ended(db_session, ComputeInstance(id=job.id), said, now=T)
    with pytest.raises(ValidationFailed):
        job_shell.ended(db_session, instance, {"session": "x"}, now=T)


def test_the_team_and_admins_can_end_it(db_session, member, make_actor, admin, running) -> None:
    job, instance = running
    opened = _open(db_session, admin, job, reason="Look.")
    _connect(db_session, opened, instance)
    with pytest.raises(NotAllowed):
        job_shell.end_shell(db_session, make_actor(groups=frozenset({GROUP_MEMBER})), job, now=T)
    job_shell.end_shell(db_session, member, job, now=T)
    assert (opened.row.end_reason, opened.row.ended_by_id) == ("stopped", member.user.id)
    assert _beat(db_session, instance) is None
    job_shell.end_shell(db_session, member, job, now=T)  # nothing to do


def test_an_admin_says_why_they_end_a_members_shell(db_session, member, admin, running) -> None:
    job, _ = running
    opened = _open(db_session, member, job)
    with pytest.raises(ValidationFailed):
        job_shell.end_shell(db_session, admin, job, now=T, reason=" ")
    job_shell.end_shell(db_session, admin, job, now=T, reason="The machine is needed.")
    assert opened.row.end_reason == "stopped"
    [audited] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == job_shell.AUDIT_ENDED))
    assert (audited.actor_id, audited.reason) == (admin.user.id, "The machine is needed.")
    own = _open(db_session, admin, job, reason="Look.")
    job_shell.end_shell(db_session, admin, job, now=T)
    assert own.row.end_reason == "stopped"


# -- The worker's look -----------------------------------------------------------------------------------------------


def test_the_worker_asks_weave_again(db_session, admin, running, monkeypatch) -> None:
    job, instance = running
    weave = current_weave[0]
    opened = _open(db_session, admin, job, reason="Look.")
    _connect(db_session, opened, instance)
    assert job_shell.check(db_session, weave, now=T + MINUTE) == 0
    assert opened.row.checked_at == T + MINUTE

    def down(*args, **kwargs):
        raise WeaveUnavailableError("down")

    with monkeypatch.context() as patch:
        patch.setattr(weave, "get_user", down)
        assert job_shell.check(db_session, weave, now=T + 2 * MINUTE) == 0
    assert opened.row.checked_at == T + MINUTE and opened.row.ended_at is None

    weave.set_roles(admin.user.weave_sub, [])
    assert job_shell.check(db_session, weave, now=T + 3 * MINUTE) == 1
    assert opened.row.end_reason == "revoked"


def test_the_worker_ends_what_a_silent_machine_left(db_session, member, running) -> None:
    job, instance = running
    opened = _open(db_session, member, job)
    _connect(db_session, opened, instance)
    ends = opened.row.ends_at
    opened.row.checked_at = ends
    assert job_shell.check(db_session, current_weave[0], now=ends + MINUTE) == 0  # its runner may still say how
    assert job_shell.check(db_session, current_weave[0], now=ends + 3 * MINUTE) == 1
    assert opened.row.end_reason == "time"
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ComputeShellSession)) == 1
