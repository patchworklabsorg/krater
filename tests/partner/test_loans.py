"""Production lends a partner's machine to staging (`krater.partner.loans`), and what its agent hears of it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.models import AuditEvent, PartnerAssignment, PartnerMachine
from krater.partner import loans
from krater.partner.agent import FREE_SECONDS
from krater.providers import Launch
from krater.providers.errors import ProviderRequestFailedError
from krater.providers.types import OfferQuery, Phase
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from tests.conftest import ADMIN_SUB, REVIEWER_SUB
from tests.partner.support import Clock, make_client, make_sites, poll, report

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
QUERY = OfferQuery(rental_type="bid", gpu_names=("RTX 3090",), num_gpus=1, disk_gb=32)


@pytest.fixture
def sites():
    return make_sites()


@pytest.fixture
def admin(login_as) -> Actor:
    return Actor(user=login_as(ADMIN_SUB), groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
def site_client(db_session, sites, clock):
    return make_client(db_session, sites, clock)


@pytest.fixture
def machine(db_session, sites) -> PartnerMachine:
    poll(db_session, sites, NOW, loan="home")
    return db_session.scalars(sa.select(PartnerMachine)).one()


def _release(db_session, admin, machine, **changes) -> PartnerMachine:
    options = {"hours": 4, "keep": False, "stop_jobs": False, "reason": "a test on staging", "now": NOW, **changes}
    return loans.release(db_session, admin, machine.id, **options)


def _job(site_client, label="krater-job-1", **more) -> str:
    launch = Launch(
        label=label, image="", bootstrap="", env={"KRATER_JOB_TOKEN": "secret"}, disk_gb=32, num_gpus=1, **more
    )
    return site_client.create_instance(site_client.search_offers(QUERY)[0].id, launch)


def test_a_free_machine_goes_at_the_next_poll_and_gets_no_job_from_the_order_on(
    db_session, sites, admin, site_client, machine
) -> None:
    offer = site_client.search_offers(QUERY)[0]
    assert poll(db_session, sites, NOW, loan="home")["lend"] is False

    _release(db_session, admin, machine)

    assert site_client.search_offers(QUERY) == []
    with pytest.raises(ProviderRequestFailedError, match="no 1 free GPUs"):  # also one that was found before
        site_client.create_instance(
            offer.id, Launch(label="krater-job-2", image="", bootstrap="", env={}, disk_gb=32, num_gpus=1)
        )
    answer = poll(db_session, sites, NOW, loan="home")
    assert answer["lend"] is True and answer["poll_seconds"] == FREE_SECONDS
    away = poll(db_session, sites, NOW, available=False, loan="lent")
    assert away["lend"] is True and away["poll_seconds"] == FREE_SECONDS


def test_a_machine_with_a_job_needs_a_yes_and_the_job_saves_first(
    db_session, sites, admin, site_client, clock, machine
) -> None:
    key = _job(site_client)
    running = report(poll(db_session, sites, NOW, loan="home"), "running")
    poll(db_session, sites, NOW, jobs=running, loan="home")
    window = site_client.show_instance(key).ends_at

    with pytest.raises(InvalidState, match="has 1 running job. Tick the box"):
        _release(db_session, admin, machine)
    assert machine.lend_kind is None

    _release(db_session, admin, machine, stop_jobs=True)
    seen = site_client.show_instance(key)
    assert seen.phase is Phase.RUNNING  # it goes on until it has saved
    assert seen.ends_at == NOW + loans.SAVES_WITHIN < window
    assert poll(db_session, sites, NOW, jobs=running, loan="home")["lend"] is False

    site_client.destroy_instance(key)
    answer = poll(db_session, sites, NOW, jobs=running, loan="home")
    assert answer["lend"] is False and answer["stop"] == [key]  # its processes are still there
    assert poll(db_session, sites, NOW, loan="home")["lend"] is True


def test_the_time_is_over(db_session, sites, admin, site_client, machine) -> None:
    _release(db_session, admin, machine, hours=2)
    later = NOW + timedelta(hours=2)
    assert poll(db_session, sites, later - timedelta(seconds=1), available=False, loan="lent")["lend"] is True
    answer = poll(db_session, sites, later, available=False, loan="lent")
    assert answer["lend"] is False and answer["poll_seconds"] == FREE_SECONDS
    assert machine.lend_kind is machine.lend_at is machine.lend_until is None
    site_client._clock.now = later
    assert site_client.search_offers(QUERY) == []  # staging still gives it back
    poll(db_session, sites, later, loan="home")
    assert len(site_client.search_offers(QUERY)) == 1


def test_taking_it_back(db_session, sites, admin, machine) -> None:
    with pytest.raises(InvalidState, match="isn't lent"):
        loans.take_back(db_session, admin, machine.id, reason="x", now=NOW)
    _release(db_session, admin, machine, keep=True)
    assert machine.lend_kind == loans.FORCED
    with pytest.raises(ValidationFailed):
        loans.take_back(db_session, admin, machine.id, reason=" ", now=NOW)
    loans.take_back(db_session, admin, machine.id, reason="a job needs it", now=NOW)
    assert poll(db_session, sites, NOW, available=False, loan="lent")["lend"] is False

    audits = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action.in_([loans.AUDIT_RELEASED, loans.AUDIT_TAKEN_BACK]))
    ).all()
    assert {each.action: each.reason for each in audits} == {
        loans.AUDIT_RELEASED: "a test on staging",
        loans.AUDIT_TAKEN_BACK: "a job needs it",
    }


def test_a_second_release_sets_a_new_end(db_session, admin, machine) -> None:
    _release(db_session, admin, machine, hours=1)
    _release(db_session, admin, machine, hours=8, keep=True, now=NOW + timedelta(minutes=30))
    assert machine.lend_until == NOW + timedelta(hours=8, minutes=30)
    assert machine.lend_at == NOW and machine.lend_kind == loans.FORCED


@pytest.mark.parametrize("hours", [None, 0, -1, loans.HOURS_MAX + 1])
def test_the_hours_have_limits(db_session, admin, machine, hours) -> None:
    with pytest.raises(ValidationFailed) as caught:
        _release(db_session, admin, machine, hours=hours, reason="")
    assert set(caught.value.errors) == {"hours", "reason"}


def test_who_and_what(db_session, sites, login_as, admin, machine) -> None:
    reviewer = Actor(user=login_as(REVIEWER_SUB), groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    with pytest.raises(NotAllowed):
        _release(db_session, reviewer, machine)
    with pytest.raises(NotAllowed):
        loans.take_back(db_session, reviewer, machine.id, reason="x", now=NOW)
    with pytest.raises(NotFound):
        loans.take_back(db_session, admin, uuid.uuid4(), reason="x", now=NOW)
    machine.token_sha256, machine.site_token_ok = None, False
    db_session.flush()
    with pytest.raises(InvalidState, match="isn't approved"):
        _release(db_session, admin, machine)


def test_a_machine_without_the_second_agent_cant_be_lent(db_session, sites, admin, machine) -> None:
    for said in ({}, {"loan": "somewhere"}, {"loan": 1}, {"loan": ["home"]}):
        assert poll(db_session, sites, NOW, **said)["lend"] is False
        assert machine.loan is None
        with pytest.raises(InvalidState, match="no agent for staging"):
            _release(db_session, admin, machine)


def test_what_a_team_reads_names_no_staging(db_session, sites, site_client, machine) -> None:
    key = _job(site_client)
    running = report(poll(db_session, sites, NOW, loan="home"), "running")
    poll(db_session, sites, NOW, jobs=running, available=False, loan="leaving")
    assert site_client.show_instance(key).status_msg == "the machine is needed elsewhere"
    assert db_session.scalars(sa.select(PartnerAssignment)).one().agent_phase == "interrupted"
