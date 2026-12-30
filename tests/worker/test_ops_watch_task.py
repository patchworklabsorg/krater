"""The admin alerts' task (`krater.worker.app.ops_watch`)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

from krater.services.network_watch import SteadyNetwork
from krater.worker.app import NETWORK_CHECK, STEADY_NETWORK, ops_watch


def test_it_tells_the_checks_since_when_machines_could_reach_krater() -> None:
    assert isinstance(STEADY_NETWORK, SteadyNetwork) and STEADY_NETWORK._check is NETWORK_CHECK
    since = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    with (
        patch("krater.worker.app.ops_alerts") as alerts,
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.STEADY_NETWORK") as steady,
    ):
        steady.up_since.return_value = since
        ops_watch.func(timestamp=1_797_951_600)

    assert alerts.check.call_args.kwargs["up_since"] == since
    alerts.deliver.assert_called_once()
