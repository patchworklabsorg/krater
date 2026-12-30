"""One token for each partner machine (`krater.partner.machine_tokens`, and how `krater.partner.agent` checks it)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.models import AuditEvent, PartnerAssignment, PartnerMachine, PartnerName
from krater.partner import agent, machine_tokens
from krater.partner.client import AGENT_FRESH
from krater.partner.sites import parse
from krater.providers.types import OfferQuery, Phase
from krater.services import partner_usage
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from tests.conftest import ADMIN_SUB, REVIEWER_SUB
from tests.partner.support import CODE, STORE, TOKEN, Clock, make_client, make_sites, poll_body, site_entry

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
OWN = "the-machines-own-token"
SUM = machine_tokens.digest(OWN)
OTHER = machine_tokens.digest("another-agents-token")


@pytest.fixture
def sites():
    return make_sites()


@pytest.fixture
def admin(login_as) -> Actor:
    return Actor(user=login_as(ADMIN_SUB), groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))


def _poll(db_session, sites, token=TOKEN, *, machine="m-1", now=NOW, **body) -> dict:
    return agent.poll(db_session, sites, token, poll_body(machine, **body), store=STORE, now=now)


def _ask(db_session, sites, sum_=SUM, *, token=TOKEN, machine="m-1", now=NOW) -> str:
    body = {**poll_body(machine), "token_sha256": sum_}
    return agent.ask_for_token(db_session, sites, token, body, now=now)["state"]


def _machine(db_session, key="m-1") -> PartnerMachine:
    return db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == key)).one()


@pytest.fixture
def existing(db_session, sites) -> PartnerMachine:
    """A machine from before machines had tokens, as the migration leaves it."""
    _poll(db_session, sites)
    machine = _machine(db_session)
    machine.site_token_ok = True
    db_session.flush()
    return machine


def _job(db_session, machine, label="krater-job-1") -> PartnerAssignment:
    row = PartnerAssignment(
        machine_id=machine.id,
        label=label,
        gpu_indexes=[0],
        disk_gb=32,
        launch={"project": str(uuid.uuid4())},
        launch_env={"KRATER_JOB_TOKEN": "secret"},
        created_at=NOW,
    )
    db_session.add(row)
    db_session.flush()
    return row


def _offers(db_session, sites, now=NOW) -> list:
    query = OfferQuery(rental_type="bid", gpu_names=("RTX 3090",), num_gpus=1, disk_gb=32)
    return make_client(db_session, sites, Clock(now)).search_offers(query)


# -- Machines that were there before -------------------------------------------------------------------------------


def test_an_existing_machine_goes_on_with_the_sites_token_until_its_agent_asks(db_session, sites, existing) -> None:
    job = _job(db_session, existing)

    assert [each["id"] for each in _poll(db_session, sites)["jobs"]] == [str(job.id)]
    assert len(_offers(db_session, sites)) == 1


def test_an_existing_machine_gets_its_token_at_once_and_its_job_goes_on(db_session, sites, existing) -> None:
    job = _job(db_session, existing)

    assert _ask(db_session, sites) == machine_tokens.ASSIGNED

    assert (existing.token_sha256, existing.token_at, existing.site_token_ok) == (SUM, NOW, False)
    answer = _poll(db_session, sites, OWN)
    assert [each["id"] for each in answer["jobs"]] == [str(job.id)] and answer["stop"] == []
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == machine_tokens.AUDIT_ASSIGNED))
    assert event.actor_id is None and event.payload == {"machine": existing.name}


def test_asking_again_after_a_lost_answer_gives_the_same(db_session, sites, existing) -> None:
    assert [_ask(db_session, sites) for _ in range(3)] == [machine_tokens.ASSIGNED] * 3
    assert existing.refused_at is None


def test_the_sites_token_stops_working_for_a_machine_with_its_own(db_session, sites, existing) -> None:
    _job(db_session, existing)
    _ask(db_session, sites)

    with pytest.raises(NotAllowed):
        _poll(db_session, sites, TOKEN, now=NOW + timedelta(minutes=1), available=False)

    db_session.expire_all()
    # The report changed nothing, and admins see that somebody tried.
    assert existing.available is True and existing.last_seen_at == NOW
    assert existing.refused_at == NOW + timedelta(minutes=1)


def test_nobody_can_take_a_machine_over_with_the_sites_token(db_session, sites, existing) -> None:
    _ask(db_session, sites)

    assert _ask(db_session, sites, OTHER) == machine_tokens.TAKEN
    assert existing.token_sha256 == SUM and existing.asked_sha256 is None and existing.refused_at == NOW


# -- One machine's token is only its own ---------------------------------------------------------------------------


def test_a_machines_token_is_refused_for_every_other_machine(db_session, sites, existing) -> None:
    _ask(db_session, sites)
    _poll(db_session, sites, machine="m-2")
    other = _machine(db_session, "m-2")
    other.site_token_ok = True
    _job(db_session, other)

    for key in ("m-2", "m-new"):
        with pytest.raises(NotAllowed):
            _poll(db_session, sites, OWN, machine=key)
    with pytest.raises(NotAllowed):  # nor does it let another machine in
        _ask(db_session, sites, OTHER, token=OWN, machine="m-new")
    assert db_session.scalar(sa.select(sa.func.count()).select_from(PartnerMachine)) == 2


def test_two_machines_cant_have_the_same_token(db_session, sites, existing) -> None:
    _ask(db_session, sites)

    with pytest.raises(ValidationFailed):
        _ask(db_session, sites, SUM, machine="m-2")


def test_a_machines_token_ends_with_its_site(db_session, sites, existing) -> None:
    _ask(db_session, sites)

    for gone in (make_sites(ended=True), parse({"sites": [site_entry(code="PTN-1111", token_sha256="b" * 64)]})):
        with pytest.raises(NotAllowed):
            _poll(db_session, gone, OWN)


# -- New machines wait ---------------------------------------------------------------------------------------------


def test_a_new_machine_waits_and_gets_no_job_or_offer(db_session, sites) -> None:

    assert _ask(db_session, sites) == machine_tokens.WAITING

    answer = _poll(db_session, sites)
    assert answer["jobs"] == [] and _offers(db_session, sites) == []
    with pytest.raises(NotAllowed):
        _poll(db_session, sites, OWN)


def test_a_new_machine_that_never_asks_gets_no_job_either(db_session, sites) -> None:
    _poll(db_session, sites)
    machine = _machine(db_session)
    job = _job(db_session, machine)

    answer = _poll(db_session, sites, jobs=[{"id": str(job.id), "phase": "running"}])

    assert answer["jobs"] == [] and answer["stop"] == [str(job.id)] and _offers(db_session, sites) == []


def test_an_admin_approves_the_token_whose_fingerprint_they_saw(db_session, sites, admin) -> None:
    _ask(db_session, sites)
    machine = _machine(db_session)

    machine_tokens.approve(db_session, admin, machine.id, asked_sha256=SUM, reason=" Compared it. ", now=NOW)

    assert machine.token_sha256 == SUM and machine.asked_sha256 is None
    assert _poll(db_session, sites, OWN)["jobs"] == [] and len(_offers(db_session, sites)) == 1
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == machine_tokens.AUDIT_APPROVED))
    assert (event.actor_id, event.reason) == (admin.user.id, "Compared it.")
    assert SUM not in str(event.payload)


def test_a_poll_that_crossed_the_approval_isnt_shown_as_misuse(db_session, sites, admin) -> None:
    assert _ask(db_session, sites) == machine_tokens.WAITING  # the agent polls with the site's token next
    machine = _machine(db_session)
    machine_tokens.approve(db_session, admin, machine.id, asked_sha256=SUM, reason="Compared it.", now=NOW)

    with pytest.raises(NotAllowed):
        _poll(db_session, sites, now=NOW + timedelta(seconds=1))
    assert machine.refused_at == NOW + timedelta(seconds=1) and machine.refusal_to_check is None

    # Somebody who still uses it a minute later isn't the machine's own agent.
    with pytest.raises(NotAllowed):
        _poll(db_session, sites, now=NOW + timedelta(minutes=1))
    assert machine.refusal_to_check == NOW + timedelta(minutes=1)


def test_a_token_that_changed_since_the_page_loaded_isnt_approved(db_session, sites, admin) -> None:
    _ask(db_session, sites)
    _ask(db_session, sites, OTHER)
    machine = _machine(db_session)

    with pytest.raises(InvalidState):
        machine_tokens.approve(db_session, admin, machine.id, asked_sha256=SUM, reason="r", now=NOW)
    assert machine.token_sha256 is None


# -- Cancelling and removing ---------------------------------------------------------------------------------------


def test_cancelling_ends_the_token_and_moves_the_jobs(db_session, sites, existing, admin) -> None:
    _ask(db_session, sites)
    job = _job(db_session, existing)
    client = make_client(db_session, sites, Clock(NOW))
    assert client.show_instance(str(job.id)).phase is not Phase.GONE

    machine_tokens.cancel(db_session, admin, existing.id, reason="The machine was stolen.")

    assert client.show_instance(str(job.id)).phase is Phase.GONE
    assert _offers(db_session, sites) == []
    with pytest.raises(NotAllowed):
        _poll(db_session, sites, OWN)
    # The site's token gets it nothing: no jobs, and the cancelled token never comes back.
    assert _poll(db_session, sites)["jobs"] == []
    assert _ask(db_session, sites) == machine_tokens.CANCELLED
    assert _ask(db_session, sites, OTHER) == machine_tokens.WAITING


def test_cancelling_also_ends_an_existing_machines_use_of_the_sites_token(db_session, sites, existing, admin) -> None:
    _job(db_session, existing)

    machine_tokens.cancel(db_session, admin, existing.id, reason="r")

    assert _poll(db_session, sites)["jobs"] == []
    assert _ask(db_session, sites) == machine_tokens.WAITING
    with pytest.raises(InvalidState):
        machine_tokens.cancel(db_session, admin, existing.id, reason="r")


def test_no_job_goes_to_a_machine_whose_token_was_just_cancelled(db_session, sites, existing, admin) -> None:
    [offer] = _offers(db_session, sites)
    machine_tokens.cancel(db_session, admin, existing.id, reason="r")

    assert existing.last_seen_at >= NOW - AGENT_FRESH and existing.available
    assert not existing.trusted
    assert _offers(db_session, sites) == [] and offer.id == str(existing.id)


def test_only_a_machine_without_a_token_or_jobs_goes_off_the_list(db_session, sites, existing, admin) -> None:
    with pytest.raises(InvalidState):
        machine_tokens.remove(db_session, admin, existing.id, reason="r")
    _job(db_session, existing)
    machine_tokens.cancel(db_session, admin, existing.id, reason="r")
    with pytest.raises(InvalidState):
        machine_tokens.remove(db_session, admin, existing.id, reason="r")

    _ask(db_session, sites, machine="m-2")
    waiting = _machine(db_session, "m-2").id
    machine_tokens.remove(db_session, admin, waiting, reason="Nobody knows it.")
    assert db_session.get(PartnerMachine, waiting) is None


def test_a_partners_name_goes_with_its_last_machine(db_session, sites, admin) -> None:
    for machine in ("m-1", "m-2"):
        _ask(db_session, sites, machine=machine)
    partner_usage.set_name(db_session, admin, CODE, "North lab")
    db_session.add(PartnerName(site_code="PTN-0093", name="South lab"))
    db_session.flush()

    machine_tokens.remove(db_session, admin, _machine(db_session, "m-1").id, reason="Sold.")
    assert partner_usage.names(db_session) == {CODE: "North lab", "PTN-0093": "South lab"}
    machine_tokens.remove(db_session, admin, _machine(db_session, "m-2").id, reason="Sold.")
    assert partner_usage.names(db_session) == {"PTN-0093": "South lab"}


def test_only_an_admin_with_a_reason_decides(db_session, sites, existing, admin, login_as) -> None:
    reviewer = Actor(user=login_as(REVIEWER_SUB), groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    calls = (
        lambda actor, **more: machine_tokens.approve(db_session, actor, asked_sha256=SUM, now=NOW, **more),
        lambda actor, **more: machine_tokens.cancel(db_session, actor, **more),
        lambda actor, **more: machine_tokens.remove(db_session, actor, **more),
    )
    for call in calls:
        with pytest.raises(NotAllowed):
            call(reviewer, machine_id=existing.id, reason="r")
        with pytest.raises(ValidationFailed):
            call(admin, machine_id=existing.id, reason="  ")
        with pytest.raises(NotFound):
            call(admin, machine_id=uuid.uuid4(), reason="r")


def test_no_token_or_sum_is_logged(db_session, sites, existing, caplog, monkeypatch) -> None:
    for module in (agent, machine_tokens):  # the migrations of the test session turn loggers off
        monkeypatch.setattr(module.logger, "disabled", False)
    caplog.set_level(logging.DEBUG, logger="krater")
    _ask(db_session, sites)
    _ask(db_session, sites, OTHER)
    with pytest.raises(NotAllowed):
        _poll(db_session, sites, OWN, machine="m-2")
    _ask(db_session, sites, OTHER, machine="m-3")

    assert existing.name in caplog.text
    for secret in (OWN, SUM, OTHER, TOKEN):
        assert secret not in caplog.text


def test_the_fingerprint_is_the_one_the_agent_writes() -> None:
    # runner/agenttoken_test.go has the same pair.
    assert machine_tokens.fingerprint(machine_tokens.digest("a-token")) == "1f60 76e3 a47b a1de"
