"""Admins' test runs through the scheduler: each kind rents from its own provider (`krater.services.admin_tests`)."""

from __future__ import annotations

import pytest

from krater import providers
from krater.config import get_settings
from krater.models import ComputeJobState
from krater.providers.testing import FakeCloud, cloud_offer, register_fake_cloud
from krater.services import admin_tests
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, _instance
from tests.compute.test_several_providers import _run


@pytest.fixture
def cloud(monkeypatch) -> FakeCloud:
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    register_fake_cloud()
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    return FakeCloud(offers=[cloud_offer("c-1"), cloud_offer("c-2")])


def test_every_test_rents_a_machine_at_once(db_session, admin, client, fake, cloud) -> None:
    keys = [target.key for target in admin_tests.targets()]
    results = admin_tests.launch(db_session, admin, current_weave[0], keys=keys, now=NOW)
    assert len(results) == 6 and all(each.job is not None for each in results)

    _run(db_session, client, cloud)

    assert {each.job.state for each in results} == {ComputeJobState.STARTING}, {
        each.target.key: each.job.state_reason for each in results
    }
    rows = {each.target.key: _instance(db_session, each.job) for each in results}
    assert [row.provider for row in rows.values()] == [each.target.provider for each in results]
    assert [row.interruptible for row in rows.values()] == [each.target.interruptible for each in results]
