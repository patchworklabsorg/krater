"""What /start tells the runner about its machine's lifecycle (docs/compute/runner.md): whether to wait for Krater
or exit when the job is done (`Capabilities.ends_on_exit`), how to stop itself (`flag_file`), and the legacy Vast
fields only on Vast machines. The bootstrap waits only where the provider needs it."""

from __future__ import annotations

import dataclasses

import pytest

from krater import providers
from krater.compute import launch, runner_api, scheduler
from krater.config import get_settings
from krater.models import ComputeOutbid
from krater.providers.testing import FakeCloud, register_fake_cloud
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, RUNNER_SHA, SETTINGS, _instance, _pass, _submit, _token

RUN_SETTINGS = SETTINGS.model_copy(update={"compute_mode": "off", "compute_providers": ["vast", "cloud"]})


@pytest.fixture
def batch_cloud(monkeypatch):
    """A `FakeCloud` registered as `cloud` with the capabilities a test asks for."""
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])

    def make(**capabilities) -> FakeCloud:
        register_fake_cloud(**capabilities)
        return FakeCloud()

    return make


def _rent_on_cloud(db_session, member, project, client, cloud):  # noqa: F811
    job = _submit(db_session, member, project, provider="cloud", on_outbid=ComputeOutbid.MOVE)
    scheduler.run_all(
        db_session,
        RUN_SETTINGS,
        now=NOW,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"vast": client, "cloud": cloud},
    )
    row = _instance(db_session, job)
    return row, cloud.instances[row.provider_instance_id]["launch"]


def _start(db_session, token) -> runner_api.StartInfo:
    return runner_api.start(db_session, runner_api.authenticate(db_session, token), now=NOW, settings=get_settings())


def test_a_vast_runner_waits_and_still_gets_the_legacy_fields(db_session, member, project, client, fake) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)

    body = _start(db_session, _token(fake, row)).wire()

    assert body["lifecycle"] == {"on_exit": "wait"}
    assert body["vast_instance_id"] == int(row.provider_instance_id)
    assert body["vast_api_url"] == get_settings().vast_api_url
    # Vast's bootstrap still waits forever after the runner: Vast restarts a container whose main process ends.
    assert "while :; do sleep 3600; done" in str(fake.instances[row.provider_instance_id])


def test_a_provider_that_ends_on_exit_tells_the_runner_to_exit(
    db_session, member, project, client, batch_cloud
) -> None:  # noqa: F811
    cloud = batch_cloud(ends_on_exit=True)
    row, sent = _rent_on_cloud(db_session, member, project, client, cloud)

    body = _start(db_session, sent.env["KRATER_JOB_TOKEN"]).wire()

    assert body["lifecycle"] == {"on_exit": "exit"}
    assert "while :; do sleep" not in sent.bootstrap
    assert 'exec "$R"' in sent.bootstrap


def test_another_providers_machine_gets_no_legacy_vast_fields(db_session, member, project, client, batch_cloud) -> None:  # noqa: F811
    cloud = batch_cloud()
    row, sent = _rent_on_cloud(db_session, member, project, client, cloud)

    body = _start(db_session, sent.env["KRATER_JOB_TOKEN"]).wire()

    assert "vast_instance_id" not in body and "vast_api_url" not in body
    assert body["lifecycle"] == {"on_exit": "wait"}  # a cloud VM without ends_on_exit waits as Vast's do
    assert "while :; do sleep 3600; done" in sent.bootstrap


def test_a_flag_file_provider_names_the_flags_path(db_session, member, project, client, batch_cloud) -> None:  # noqa: F811
    cloud = batch_cloud(self_stop=True, self_stop_method="flag_file")
    row, sent = _rent_on_cloud(db_session, member, project, client, cloud)

    info = _start(db_session, sent.env["KRATER_JOB_TOKEN"])

    assert info.self_stop == {"method": "flag_file", "path": runner_api.SELF_STOP_FLAG_PATH}
    assert info.self_stop_after_seconds > 0


def test_a_self_stop_method_the_runner_doesnt_know_is_refused() -> None:
    vast = providers.registered()["vast"]
    with pytest.raises(ValueError, match="self_stop_method must be one of"):
        dataclasses.replace(vast, name="other", self_stop_method="carrier_pigeon")


def test_vast_neither_ends_on_exit_nor_changes() -> None:
    assert providers.registered()["vast"].ends_on_exit is False


def test_the_bootstrap_has_no_wait_loop_when_told_not_to_wait() -> None:
    waiting = launch.bootstrap_script("0" * 64)
    exiting = launch.bootstrap_script("0" * 64, wait=False)

    assert "while :; do sleep 3600; done" in waiting
    assert "while :; do sleep" not in exiting
    # The shell becomes the runner, so the job's exit code is the runner's; a runner that never arrived fails.
    assert exiting.rstrip().endswith("exit 1")
    assert 'exec "$R"' in exiting
    # A box's script returns either way.
    assert launch.bootstrap_script("0" * 64, box=True) == launch.bootstrap_script("0" * 64, box=True, wait=False)
