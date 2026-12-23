"""Partner compute through the scheduler (`scheduler.run_all` with the `partner` provider) and its agents' polls: a job
rents a partner machine at its notional price, the agent gets it and runs it, the notional spend counts against the
budget but not as cash, and the job moves when the site's window closes, the partner takes the machine back or the
agent goes quiet."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater import providers
from krater.compute import scheduler
from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstanceState,
    ComputeJobState,
    ComputeOutbid,
    ImageImport,
    OpsAlert,
    PartnerAssignment,
)
from krater.partner.client import MIN_WINDOW_LEFT
from krater.partner.sites import BusyTimes
from krater.providers.types import NOT_TAKEN_UP, OfferQuery, Phase
from krater.services import budget, compute_settings, provider_settings
from krater.services.errors import ValidationFailed
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import RUNNER_SHA, SETTINGS, _events, _instance, _submit
from tests.partner.support import CODE, RATE, Clock, make_client, make_sites, poll, price, report

#: Sunday 2026-10-11, 12:00 UTC: two hours before the test site's window (06:00 to 14:00 UTC) closes.
NOW = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)
RUN_SETTINGS = SETTINGS.model_copy(update={"compute_mode": "off", "compute_providers": ["partner"]})


@pytest.fixture
def partner(monkeypatch, db_session, admin, project):  # noqa: F811
    """Partner compute on, for a project an admin turned it on for, as if Krater could already build SIF images."""
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    providers.register(dataclasses.replace(providers.registered()["partner"], runs_sif=False))
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["partner"])
    provider_settings.set_allowed(db_session, admin, project, ["partner"], reason="Pilot project.")
    price(db_session, NOW - timedelta(hours=1))
    sites = make_sites()
    clock = Clock(NOW)
    return sites, clock, make_client(db_session, sites, clock)


def _run(db_session, client, now) -> scheduler.PassResult:
    client._clock.now = now
    return scheduler.run_all(
        db_session,
        RUN_SETTINGS,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"partner": client},
    )


def _job(db_session, member, project, **overrides):  # noqa: F811
    spec = {
        "provider": "partner",
        "gpu_names": ("RTX 3090",),
        "target_microusd": 200_000,
        "max_microusd": 300_000,
        "on_outbid": ComputeOutbid.MOVE,
        **overrides,
    }
    return _submit(db_session, member, project, now=NOW, **spec)


def _assignment(db_session, row) -> PartnerAssignment:
    return db_session.get(PartnerAssignment, uuid.UUID(row.provider_instance_id))


def _running(db_session, member, project, partner):  # noqa: F811
    """A job the agent on m-1 has started, after two passes."""
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    first = poll(db_session, sites, NOW + timedelta(seconds=30))
    poll(db_session, sites, NOW + timedelta(seconds=40), jobs=report(first, "running"))
    _run(db_session, client, NOW + timedelta(minutes=1))
    return job, _instance(db_session, job), first


# -- Renting -------------------------------------------------------------------------------------------------


def test_a_job_rents_a_partner_machine_at_the_notional_rate(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)

    result = _run(db_session, client, NOW)

    row = _instance(db_session, job)
    assert result.rented == [row.label]
    assert row.provider == "partner" and row.provider_machine_id == f"{CODE}/m-1"
    assert row.gpu_name == "RTX 3090" and row.gpu_microusd == RATE and row.disk_microusd == 0
    assert row.interruptible is True
    assignment = _assignment(db_session, row)
    assert assignment.gpu_indexes == [0] and assignment.label == row.label


def test_the_agent_gets_the_job_and_its_token_only_until_it_reports_it(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    row = _instance(db_session, job)

    first = poll(db_session, sites, NOW + timedelta(seconds=30))
    again = poll(db_session, sites, NOW + timedelta(seconds=40))  # its answer was lost: it asks again
    reported = poll(db_session, sites, NOW + timedelta(seconds=50), jobs=report(again, "starting"))

    [given] = first["jobs"]
    assert given["label"] == row.label and given["gpu_indexes"] == [0] and given["image"] == job.image
    assert given["project"] == str(project.id)
    assert given["env"]["KRATER_JOB_ID"] == str(job.id) and "KRATER_JOB_TOKEN" in given["env"]
    assert again["jobs"][0]["env"] == given["env"]
    assert "env" not in reported["jobs"][0]
    assert _assignment(db_session, row).launch_env is None
    assert first["stop_by"] == "2026-10-11T14:00:00+00:00"


def test_the_job_runs_once_the_agent_says_so_and_spends_notional_money_not_cash(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, _ = _running(db_session, member, project, partner)
    assert row.state is ComputeInstanceState.RUNNING and job.state is ComputeJobState.RUNNING

    running = [{"id": str(_assignment(db_session, row).id), "phase": "running"}]
    poll(db_session, sites, NOW + timedelta(minutes=30), jobs=running)
    _run(db_session, client, NOW + timedelta(minutes=31))

    # 30 minutes running at $0.15/h: $0.075, rounded up to 8 cents. All of it counts against the budget, none as cash.
    snapshot = budget.latest_snapshot(db_session, project)
    assert snapshot.estimated_spend_cents == 8
    assert snapshot.cash_spend_cents == 0


def test_two_jobs_share_a_two_gpu_machine_with_a_gpu_each(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    first = _job(db_session, member, project)
    second = _job(db_session, member, project, name="eval")

    _run(db_session, client, NOW)  # one offer per machine a pass
    _run(db_session, client, NOW + timedelta(minutes=1))

    indexes = sorted(_assignment(db_session, _instance(db_session, job)).gpu_indexes[0] for job in (first, second))
    assert indexes == [0, 1]


# -- When a machine gets no work -----------------------------------------------------------------------------


def _offers(client, **query) -> list:
    return client.search_offers(OfferQuery(rental_type="bid", gpu_names=("RTX 3090",), **query))


def test_no_offers_outside_the_window_or_with_less_than_an_hour_of_it_left(db_session, partner) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    assert len(_offers(client)) == 1

    clock.now = NOW + timedelta(hours=1, minutes=1)  # 13:01, 59 minutes left
    poll(db_session, sites, clock.now)
    assert _offers(client) == []
    clock.now = NOW + timedelta(hours=3)  # 15:00, closed
    poll(db_session, sites, clock.now)
    assert _offers(client) == []


def test_no_offers_for_on_demand_more_gpus_than_free_or_another_model(db_session, partner) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW)

    assert client.search_offers(OfferQuery(rental_type="ondemand", gpu_names=("RTX 3090",))) == []
    assert _offers(client, num_gpus=3) == []
    assert client.search_offers(OfferQuery(rental_type="bid", gpu_names=("RTX 4090",))) == []
    assert _offers(client, num_gpus=2)[0].interruptible_price * 1_000_000 == 2 * RATE


def test_no_offers_from_a_machine_the_partner_uses_or_whose_agent_went_quiet(db_session, partner) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW, available=False)
    assert _offers(client) == []

    poll(db_session, sites, NOW)
    clock.now = NOW + timedelta(minutes=3)
    assert _offers(client) == []


def test_no_offers_without_a_price_for_the_gpu_model(db_session, partner) -> None:
    sites, clock, client = partner
    clock.now = NOW + timedelta(days=40)  # the only sample is 40 days old
    poll(db_session, sites, clock.now - timedelta(hours=26 * 24 + 10))  # irrelevant to the price
    poll(db_session, sites, clock.now)

    assert _offers(client) == []


def test_no_offers_while_the_sites_busy_source_has_never_answered(db_session, partner) -> None:
    sites, clock, _ = partner
    busy_sites = make_sites(busy_source="private_partner:busy")

    def down(spec):
        raise ModuleNotFoundError(spec)

    client = make_client(db_session, busy_sites, clock, busy=BusyTimes(resolve=down))
    poll(db_session, busy_sites, NOW)

    assert _offers(client) == []


# -- Moving the job ------------------------------------------------------------------------------------------


def test_before_the_window_closes_the_job_saves_then_moves(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, _ = _running(db_session, member, project, partner)
    deadline = compute_settings.effective_policy(db_session, project).box_sync_deadline_minutes
    assignment = _assignment(db_session, row)
    closing = datetime(2026, 10, 11, 14, 0, tzinfo=UTC) - timedelta(minutes=deadline)

    poll(db_session, sites, closing - timedelta(seconds=10), jobs=[{"id": str(assignment.id), "phase": "running"}])
    _run(db_session, client, closing)

    assert row.stop_requested_at == closing
    assert "Partner compute takes the machine back soon" in job.state_reason and "UTC" not in job.state_reason
    assert row.state is ComputeInstanceState.RUNNING

    row.last_synced_at = closing + timedelta(minutes=1)  # the runner uploaded its checkpoints
    poll(db_session, sites, closing + timedelta(minutes=1), jobs=[{"id": str(assignment.id), "phase": "running"}])
    _run(db_session, client, closing + timedelta(minutes=2))

    assert row.state is ComputeInstanceState.DESTROYED and row.destroy_reason == scheduler.ENDED_BY_PROVIDER
    # Queued again; the window has under an hour left, so it waits for the next one.
    assert job.state is ComputeJobState.QUEUED and job.attempts == 1
    assert "ending" in _events(db_session, job)
    answer = poll(
        db_session, sites, closing + timedelta(minutes=2), jobs=[{"id": str(assignment.id), "phase": "running"}]
    )
    assert answer["stop"] == [str(assignment.id)] and answer["jobs"] == []


def test_the_partner_taking_the_machine_back_moves_the_job(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)

    poll(db_session, sites, NOW + timedelta(minutes=2), available=False, jobs=report(first, "interrupted"))
    _run(db_session, client, NOW + timedelta(minutes=2))

    assert row.state is ComputeInstanceState.DESTROYED and row.destroy_reason == scheduler.ENDED_BY_PROVIDER
    assert job.state is ComputeJobState.QUEUED


def test_an_agent_that_goes_quiet_loses_its_jobs(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, _ = _running(db_session, member, project, partner)

    _run(db_session, client, NOW + timedelta(minutes=7))

    assert row.state is ComputeInstanceState.DESTROYED
    assert job.state is ComputeJobState.QUEUED
    assert "gone" in _events(db_session, job)


# -- Who may use it ------------------------------------------------------------------------------------------


def test_a_project_without_partner_compute_turned_on_may_not_use_it(
    db_session, admin, member, project, partner
) -> None:  # noqa: F811
    provider_settings.set_allowed(db_session, admin, project, None, reason="Back to the defaults.")

    with pytest.raises(ValidationFailed) as refused:
        _job(db_session, member, project)

    assert "until an admin turns it on for the project" in refused.value.errors["provider"]


def test_submit_refuses_partner_compute_until_krater_builds_sif_images(
    db_session, admin, member, project, monkeypatch
) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["partner"])
    provider_settings.set_allowed(db_session, admin, project, ["partner"], reason="Pilot project.")

    with pytest.raises(ValidationFailed) as refused:
        _job(db_session, member, project)

    assert "runs only Apptainer images" in refused.value.errors["provider"]


# -- After review ----------------------------------------------------------------------------------------------


def test_a_long_sync_deadline_doesnt_end_a_job_as_soon_as_it_starts(
    db_session, admin, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    compute_settings.set_project_overrides(
        db_session, admin, project=project, overrides={"box_sync_deadline_minutes": 120}, reason="Big checkpoints."
    )
    job, row, first = _running(db_session, member, project, partner)  # 12:01, the window closes at 14:00

    poll(db_session, sites, NOW + timedelta(minutes=2), jobs=report(first, "running"))
    _run(db_session, client, NOW + timedelta(minutes=2))

    assert row.state is ComputeInstanceState.RUNNING and row.stop_requested_at is None
    assert scheduler.ENDING_LEAD_MAX < MIN_WINDOW_LEFT


def test_a_job_that_ended_on_the_machine_is_told_to_stop_not_given_again(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)

    answer = poll(db_session, sites, NOW + timedelta(minutes=2), jobs=report(first, "exited", "on gpu-07.example"))

    assert answer["jobs"] == [] and answer["stop"] == [first["jobs"][0]["id"]]
    _run(db_session, client, NOW + timedelta(minutes=2))
    # Members read the events: the agent's own words may name the partner's hosts.
    messages = db_session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.job_id == job.id)).all()
    assert messages and all("gpu-07" not in (message or "") for message in messages)
    assert "gpu-07" not in (job.state_reason or "")


def test_a_gpu_stays_held_until_the_agent_stops_the_job_on_it(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)
    assignment = _assignment(db_session, row)
    clock.now = NOW + timedelta(minutes=2)
    client.destroy_instance(row.provider_instance_id)  # say, its budget ran out

    assert _offers(client, num_gpus=2) == []  # GPU 0 is still busy until the agent stops the job

    poll(db_session, sites, clock.now, jobs=report(first, "running"))  # not stopped yet
    assert _offers(client, num_gpus=2) == []
    poll(db_session, sites, clock.now + timedelta(minutes=10), jobs=report(first, "running"))  # slow to stop
    clock.now += timedelta(minutes=10)
    assert _offers(client, num_gpus=2) == []
    poll(db_session, sites, clock.now + timedelta(seconds=30))  # stopped: it no longer reports the job
    assert assignment.released_at is not None
    assert len(_offers(client, num_gpus=2)) == 1


def test_a_job_the_agent_hasnt_picked_up_counts_against_the_machines_free_disk(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW)  # 380 GB free
    _job(db_session, member, project, disk_gb=300)
    _run(db_session, client, NOW)

    assert _offers(client, disk_gb=100) == []
    assert len(_offers(client, disk_gb=80)) == 1


def test_with_no_live_site_left_the_jobs_on_partner_machines_move(db_session, member, project, partner) -> None:  # noqa: F811
    from krater.partner import get_partner_client
    from krater.partner.sites import Sites

    sites, clock, client = partner
    job, row, _ = _running(db_session, member, project, partner)

    assert get_partner_client(RUN_SETTINGS.model_copy(update={"partner_sites_file": "/nonexistent.json"})) is not None
    assert get_partner_client(RUN_SETTINGS.model_copy(update={"partner_sites_file": ""})) is None  # not set up here
    _run(db_session, make_client(db_session, Sites(), clock), NOW + timedelta(minutes=2))

    assert row.state is ComputeInstanceState.DESTROYED and job.state is ComputeJobState.QUEUED


def test_while_the_window_is_closed_the_agent_is_told_to_stop_by_now(db_session, partner) -> None:
    sites, clock, client = partner
    closed = NOW + timedelta(hours=3)

    assert poll(db_session, sites, closed)["stop_by"] == closed.isoformat()


def test_a_machine_free_again_before_the_next_pass_doesnt_get_back_the_jobs_it_stopped(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)

    taken = poll(db_session, sites, NOW + timedelta(minutes=2), available=False, jobs=report(first, "running"))
    back = poll(db_session, sites, NOW + timedelta(minutes=2, seconds=30))

    assert taken["stop"] == [first["jobs"][0]["id"]] and back["jobs"] == []
    _run(db_session, client, NOW + timedelta(minutes=3))
    # Moved: the agent stopped it, so it starts again from its checkpoint, here on the same machine.
    assert row.state is ComputeInstanceState.DESTROYED and row.destroy_reason == scheduler.ENDED_BY_PROVIDER
    assert job.state in (ComputeJobState.QUEUED, ComputeJobState.STARTING)


def test_a_job_the_partner_took_back_stays_ended_while_the_agent_is_still_stopping_it(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)
    poll(db_session, sites, NOW + timedelta(minutes=2), available=False, jobs=report(first, "running"))

    # Free again before the next pass, with the job's process still going down.
    clock.now = NOW + timedelta(minutes=2, seconds=30)
    back = poll(db_session, sites, clock.now, jobs=report(first, "running"))

    assert back["jobs"] == [] and back["stop"] == [first["jobs"][0]["id"]]
    assert client.show_instance(row.provider_instance_id).phase is Phase.GONE


def test_a_job_that_exited_stays_exited_when_the_partner_then_takes_the_machine_back(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)
    poll(db_session, sites, NOW + timedelta(minutes=2), jobs=report(first, "exited"))

    poll(db_session, sites, NOW + timedelta(minutes=3), available=False, jobs=report(first, "exited"))

    assert _assignment(db_session, row).agent_phase == "exited"


def test_a_gpu_the_partner_took_back_stays_held_until_the_agent_stops_the_job_on_it(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)
    poll(db_session, sites, NOW + timedelta(minutes=2), available=False, jobs=report(first, "running"))
    clock.now = NOW + timedelta(minutes=2, seconds=30)
    client.destroy_instance(row.provider_instance_id)

    poll(db_session, sites, clock.now, jobs=report(first, "running"))  # free again, not stopped yet
    assert _offers(client, num_gpus=2) == []
    poll(db_session, sites, clock.now + timedelta(seconds=30))
    assert len(_offers(client, num_gpus=2)) == 1


def test_a_gpu_stays_held_after_exited_until_the_agent_stops_reporting_the_job(
    db_session, member, project, partner
) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)
    clock.now = NOW + timedelta(minutes=2)
    poll(db_session, sites, clock.now, jobs=report(first, "exited"))
    client.destroy_instance(row.provider_instance_id)

    # `exited` may be wrong, and the job's processes may still be there: another job must not get its GPU yet.
    assert _offers(client, num_gpus=2) == []
    poll(db_session, sites, clock.now, jobs=report(first, "exited"))
    assert _offers(client, num_gpus=2) == []
    poll(db_session, sites, clock.now + timedelta(seconds=30))
    assert len(_offers(client, num_gpus=2)) == 1


def test_a_job_no_agent_ever_got_frees_its_gpus_at_once(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    assert _offers(client, num_gpus=2) == []

    client.destroy_instance(_instance(db_session, job).provider_instance_id)

    assert len(_offers(client, num_gpus=2)) == 1


# -- Image signatures ----------------------------------------------------------------------------------------


def test_a_machine_gets_only_a_sif_of_a_key_that_it_trusts(db_session, partner) -> None:
    sites, clock, client = partner
    ours, others = "a" * 64, "b" * 64

    def gets(**query) -> bool:
        return bool(_offers(client, **query))

    poll(db_session, sites, NOW)  # an older agent, or one without keys
    assert gets() and gets(image_key=ours)  # signing is off, or was just turned off
    assert not gets(image_key=ours, must_verify=True)
    poll(db_session, sites, NOW, image_keys=[ours])
    assert gets(image_key=ours, must_verify=True) and gets(image_key=ours)
    # It would refuse these, and the job would fail for it.
    assert not gets(image_key=others, must_verify=True) and not gets(image_key=None)
    poll(db_session, sites, NOW, image_keys=[others, ours])
    assert gets(image_key=ours, must_verify=True) and gets(image_key=others, must_verify=True)
    poll(db_session, sites, NOW)  # the keys were taken out of its configuration
    assert not gets(image_key=ours, must_verify=True)


@pytest.mark.parametrize("keys", ["a" * 64, ["a" * 63], ["A" * 64], [1], ["a" * 64] * 17])
def test_image_keys_that_krater_cant_read_are_refused(db_session, partner, keys) -> None:
    with pytest.raises(ValidationFailed) as refused:
        poll(db_session, partner[0], NOW, image_keys=keys)
    assert "image_keys" in refused.value.errors


def test_a_machine_that_refuses_the_image_ends_the_job_and_an_admin_is_told(
    db_session,
    member,
    project,
    partner,
    monkeypatch,  # noqa: F811
) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    first = poll(db_session, sites, NOW + timedelta(seconds=30))
    said = [
        {**each, "image_unverified": True} for each in report(first, "interrupted", "the image failed verification")
    ]
    poll(db_session, sites, NOW + timedelta(seconds=40), jobs=said)
    _run(db_session, client, NOW + timedelta(minutes=1))

    row = _instance(db_session, job)
    assert job.state is ComputeJobState.FAILED
    assert job.state_reason == "Its image failed verification, so nothing of it ran. An admin has been told."
    assert "image_unverified" in _events(db_session, job) and row.destroy_reason == scheduler.IMAGE_UNVERIFIED
    alert = db_session.scalars(sa.select(OpsAlert).where(OpsAlert.key.contains("image_unverified"))).one()
    assert alert.opened_at is not None and str(job.id) in str(vars(alert))
    # No other machine gets the file.
    poll(db_session, sites, NOW + timedelta(minutes=2), machine="m-2")
    assert _run(db_session, client, NOW + timedelta(minutes=2)).rented == []


def test_only_a_job_that_was_given_back_can_have_a_wrong_image(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job, row, first = _running(db_session, member, project, partner)
    said = [{**each, "image_unverified": True} for each in report(first, "running")]
    poll(db_session, sites, NOW + timedelta(minutes=2), jobs=said)
    _run(db_session, client, NOW + timedelta(minutes=2))
    assert job.state is ComputeJobState.RUNNING


def test_a_machine_whose_keys_changed_since_the_assignment_doesnt_get_the_job(
    db_session,
    member,
    project,
    partner,  # noqa: F811
) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    row = _instance(db_session, job)
    assignment = _assignment(db_session, row)
    assignment.launch = {**assignment.launch, "sif_key": "images/a.sif", "sif_sha256": "b" * 64, "sif_bytes": 4}
    # The agent starts again with keys. It would refuse an image that nobody signed, and the job would fail for good.
    answer = poll(db_session, sites, NOW + timedelta(seconds=30), image_keys=["a" * 64])
    assert answer["jobs"] == [] and answer["stop"] == []
    _run(db_session, client, NOW + timedelta(minutes=1))
    assert job.state is ComputeJobState.QUEUED and "image_unverified" not in _events(db_session, job)
    # No machine had it, so it isn't a start that failed, however often it happens.
    assert row.destroy_reason == scheduler.ENDED_BY_PROVIDER and row.last_provider_status == NOT_TAKEN_UP


@pytest.mark.parametrize("rebuilt", [False, True])
def test_an_import_that_a_machine_refused_is_built_again(
    db_session,
    member,
    project,
    partner,
    rebuilt,  # noqa: F811
) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    image = ImageImport(project_id=project.id, source_digest="sha256:" + "d" * 64, source_image=job.image,
                        state="ready", needs_sif=True, sif_key="images/a.sif", sif_sha256="b" * 64, sif_bytes=4,
                        attempts=5, created_at=NOW, finished_at=NOW - timedelta(days=1))  # fmt: skip
    db_session.add(image)
    db_session.flush()
    _instance(db_session, job).sif_sha256 = "c" * 64 if rebuilt else image.sif_sha256
    job.image_import_id = image.id
    db_session.flush()
    first = poll(db_session, sites, NOW + timedelta(seconds=30))
    said = [{**each, "image_unverified": True} for each in report(first, "interrupted")]
    poll(db_session, sites, NOW + timedelta(seconds=40), jobs=said)
    _run(db_session, client, NOW + timedelta(minutes=1))
    assert job.state is ComputeJobState.FAILED
    if rebuilt:  # the file it refused was replaced since
        assert (image.state, image.attempts) == ("ready", 5)
        return
    # The refused file stays for whoever looks into it, until a new job needs the image.
    assert (image.state, image.attempts, image.sif_key) == ("pending", 0, "images/a.sif")
