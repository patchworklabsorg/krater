"""Vast's launch modes for Krater's neutral `Launch`."""

from __future__ import annotations

from decimal import Decimal

from krater.providers import Launch
from krater.providers.launch import ImageLogin
from krater.vast.launch import create_request


def _launch(**fields) -> Launch:
    return Launch(image="ubuntu:24.04", disk_gb=16, label="krater-job-x-1", bootstrap="echo hi", **fields)


def test_a_job_replaces_the_entrypoint_with_sh_in_args_mode() -> None:
    request = create_request(_launch(bid_price=Decimal("0.055"), env={"KRATER_JOB_TOKEN": "secret"}))
    assert (request.runtype, request.onstart, request.args) == ("args", "sh", ("-c", "echo hi"))
    assert request.bid_price == Decimal("0.055") and request.env == {"KRATER_JOB_TOKEN": "secret"}


def test_a_box_runs_the_bootstrap_as_vasts_ssh_startup_script() -> None:
    request = create_request(_launch(box=True))
    assert (request.runtype, request.onstart, request.args) == ("ssh_direct", "echo hi", None)
    assert request.bid_price is None


def test_a_bid_asks_vast_to_refuse_rather_than_park_a_stopped_instance() -> None:
    """Staging, 2026-11-12: with Vast's default, bids its machines couldn't start were made anyway and left stopped."""
    for box in (False, True):
        bid = create_request(_launch(bid_price=Decimal("0.055"), box=box)).to_body()
        on_demand = create_request(_launch(box=box)).to_body()
        assert bid["cancel_unavail"] is True
        assert "cancel_unavail" not in on_demand


def test_a_launch_never_shows_its_environment() -> None:
    assert "secret" not in repr(_launch(env={"KRATER_JOB_TOKEN": "secret"}))


def test_a_private_images_login_goes_to_vast_and_into_no_repr() -> None:
    login = ImageLogin("krater.example.org", "abc", "kpull_secret")
    for box in (False, True):
        launch = _launch(login=login, box=box)
        request = create_request(launch)
        assert request.to_body()["image_login"] == "-u abc -p kpull_secret krater.example.org"
        assert not any("kpull_secret" in repr(each) for each in (login, launch, request))
    assert "image_login" not in create_request(_launch()).to_body()
