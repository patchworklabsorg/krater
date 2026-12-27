"""Releasing a partner machine to staging on `/admin/compute/partner`, and taking it back."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from krater.config import get_settings
from krater.models import PartnerMachine
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.partner.support import always_open, poll

PAGE = "/admin/compute/partner"


@pytest.fixture(autouse=True)
def compute_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")


@pytest.fixture
def machine(db_session) -> PartnerMachine:
    poll(db_session, always_open(), datetime.now(UTC), loan="home")
    return db_session.scalars(sa.select(PartnerMachine)).one()


def _post(client, machine, **data):
    data = {"csrf_token": get_csrf_token(client.get("/account/ssh-keys").text), "reason": "a test", **data}
    return client.post(f"{PAGE}/machines/{machine.id}/lend", data=data, follow_redirects=True)


def test_an_admin_releases_a_machine_and_takes_it_back(client, db_session, login_as, machine) -> None:
    login_as(ADMIN_SUB)
    assert "Release to staging" in client.get(PAGE).text

    page = _post(client, machine, action="release", hours="6", keep="true").text
    assert "goes to staging once no job is left on it" in page
    assert "Going to staging" in page and "also when a job waits here" in page and "Take it back" in page
    poll(db_session, always_open(), datetime.now(UTC), available=False, loan="lent")
    page = client.get(PAGE).text
    assert "Lent to staging" in page and "Partner using it" not in page
    assert "With staging" in client.get(f"{PAGE}/machines/{machine.id}").text

    page = _post(client, machine, action="take_back").text
    assert "comes back from staging" in page and "Coming back" in page
    db_session.refresh(machine)
    assert machine.lend_kind is None


@pytest.mark.parametrize("hours", ["", "0", "1000", "-3", "4.5", "x", "９"])
def test_odd_hours_change_nothing(client, db_session, login_as, machine, hours) -> None:
    login_as(ADMIN_SUB)
    assert "Enter 1 to 168 hours." in _post(client, machine, action="release", hours=hours).text
    db_session.refresh(machine)
    assert machine.lend_kind is None


def test_an_action_that_isnt_one(client, login_as, machine) -> None:
    login_as(ADMIN_SUB)
    assert "Choose what to do" in _post(client, machine, action="sell", hours="4").text


def test_a_machine_that_cant_be_lent_has_no_button(client, db_session, login_as) -> None:
    poll(db_session, always_open(), datetime.now(UTC))
    login_as(ADMIN_SUB)
    assert "Release to staging" not in client.get(PAGE).text


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_admins(client, db_session, login_as, machine, sub) -> None:
    login_as(sub)
    assert _post(client, machine, action="release", hours="4").status_code == 403
    db_session.refresh(machine)
    assert machine.lend_kind is None


def test_it_needs_the_token_of_the_form(client, login_as, machine) -> None:
    login_as(ADMIN_SUB)
    answer = client.post(f"{PAGE}/machines/{machine.id}/lend", data={"action": "release", "hours": "4", "reason": "x"})
    assert answer.status_code in (400, 403)
