"""Releasing a partner machine to staging on `/admin/compute/partner`, and taking it back."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from krater.config import get_settings
from krater.models import PartnerMachine
from krater.services import provider_settings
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


def test_a_machine_that_krater_lent_can_be_kept_there(client, db_session, login_as, machine) -> None:
    machine.lend_kind, machine.lend_at = "idle", datetime.now(UTC)
    db_session.commit()
    login_as(ADMIN_SUB)
    page = client.get(PAGE).text
    assert "until a job needs it" in page and "Change the loan" in page
    assert "also when a job waits here" in _post(client, machine, action="release", hours="6", keep="true").text


def test_an_admin_sets_how_many_are_lent(client, db_session, login_as) -> None:
    login_as(ADMIN_SUB)
    form = {"price_multiplier": "1", "transfer_cap": "", "reason": "a test"}

    def save(**fields):
        token = get_csrf_token(client.get("/account/ssh-keys").text)
        return client.post("/admin/compute/providers/partner", data={"csrf_token": token, **form, **fields})

    assert save(lend_most="4", lend_keep="0").status_code == 200
    own = provider_settings.get(db_session, "partner")
    assert (own.lend_most, own.lend_keep) == (4, 0)
    assert 'name="lend_most" value="4"' in client.get("/admin/compute").text
    assert save(lend_most="257").status_code == 422
    assert save(lend_keep="two").status_code == 422
    save()  # a page from before this field changes nothing
    db_session.expire_all()
    assert provider_settings.get(db_session, "partner").lend_most == 4
    save(lend_most="", lend_keep="")
    db_session.expire_all()
    assert provider_settings.get(db_session, "partner").lend_most is None


def test_an_action_that_isnt_one(client, login_as, machine) -> None:
    login_as(ADMIN_SUB)
    assert "Choose what to do" in _post(client, machine, action="sell", hours="4").text


def test_the_pages_say_nothing_of_loans_until_a_machine_can_be_lent(client, db_session, login_as) -> None:
    poll(db_session, always_open(), datetime.now(UTC))
    login_as(ADMIN_SUB)
    assert "staging" not in client.get(PAGE).text
    assert "lend_most" not in client.get("/admin/compute").text
    poll(db_session, always_open(), datetime.now(UTC), loan="home")
    assert "Release to staging" in client.get(PAGE).text
    assert "lend_most" in client.get("/admin/compute").text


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
