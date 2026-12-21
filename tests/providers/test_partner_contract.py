"""The provider contract kit (`tests/providers/contract.py`) against partner compute: the real `PartnerClient` on the
test's database, with machines whose agents have just polled."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from krater import providers
from tests.partner.support import Clock, Lever, make_client, make_sites, poll, price
from tests.providers.contract import *  # noqa: F403
from tests.providers.contract import Harness

#: Inside the test site's window (06:00 to 14:00 UTC), with hours left.
NOW = datetime(2026, 10, 11, 8, 0, tzinfo=UTC)


@pytest.fixture
def harness(db_session) -> Harness:
    sites = make_sites()
    price(db_session, NOW - timedelta(hours=1))
    poll(db_session, sites, NOW, machine="m-1")
    poll(db_session, sites, NOW, machine="m-2")
    lever = Lever()
    client = make_client(db_session, sites, Clock(NOW), lever)
    return Harness(
        info=providers.registered()["partner"],
        client=client,
        missing_id="00000000-0000-0000-0000-000000000000",
        lose_next_create=lambda: setattr(lever, "lose_next", True),
        time_out=lambda: setattr(lever, "down", True),
        # Answered without the database: partner compute can't stop or start a machine, and bills nothing.
        answers_offline=frozenset({"stop_instance", "start_instance", "charges", "account_credit"}),
    )
