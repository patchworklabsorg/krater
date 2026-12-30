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
from krater.compute.search_pacing import SearchPacer
from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstanceState,
    ComputeJobState,
    ComputeOutbid,
    ImageImport,
    OpsAlert,
    PartnerAssignment,
    PartnerMachine,
)
from krater.partner.client import MIN_WINDOW_LEFT
from krater.partner.room import NO_DISK, NO_DISK_FOR, usable_disk_gb
from krater.partner.sites import BusyTimes
from krater.providers.types import NOT_TAKEN_UP, OfferQuery, Phase
from krater.services import admin_tests, budget, compute_jobs, compute_settings, partner_usage, provider_settings
from krater.services.errors import ValidationFailed
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import RUNNER_SHA, SETTINGS, _events, _instance, _submit
from tests.partner.support import CODE, RATE, Clock, make_client, make_sites, poll, report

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
    sites = make_sites()
    clock = Clock(NOW)
    return sites, clock, make_client(db_session, sites, clock)


def _run(db_session, client, now, **more) -> scheduler.PassResult:
    client._clock.now = now
    return scheduler.run_all(
        db_session,
        RUN_SETTINGS,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"partner": client},
        **more,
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


def test_a_job_rents_a_partner_machine_at_the_fixed_price(db_session, member, project, partner) -> None:  # noqa: F811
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


def test_an_admins_test_run_rents_one_at_the_fixed_price(db_session, admin, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW)
    # No project of theirs has partner compute turned on, and nobody gave a price.
    [test] = admin_tests.launch(db_session, admin, current_weave[0], keys=["partner-gpu-interruptible"], now=NOW)

    _run(db_session, client, NOW)

    assert test.refused is None and _instance(db_session, test.job).gpu_microusd == RATE
    given = poll(db_session, sites, NOW + timedelta(seconds=30))["jobs"]
    assert [each["env"]["KRATER_JOB_ID"] for each in given] == [str(test.job.id)]


def test_the_member_needs_no_price_and_pays_the_fixed_one(db_session, member, project, partner) -> None:  # noqa: F811
    job = _job(db_session, member, project, target_microusd=0, max_microusd=0)
    dear = _job(db_session, member, project, target_microusd=900_000, max_microusd=900_000)

    for each in (job, dear):
        assert (each.target_microusd, each.max_microusd) == (RATE, RATE) and not each.is_limit_order
        assert each.state_reason == "Waiting for a free machine."


def test_a_max_below_the_fixed_price_is_refused_by_name(db_session, member, project, partner) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _job(db_session, member, project, target_microusd=100_000, max_microusd=100_000)
    assert "costs $0.15 an hour" in refused.value.errors["max"]


def test_data_never_asks_for_confirmation_where_the_price_is_fixed(db_session, member, project, partner) -> None:  # noqa: F811
    assert _job(db_session, member, project, data_in_gb=90_000).state is ComputeJobState.QUEUED


def test_a_queued_job_starts_at_the_price_an_admin_set_since(db_session, admin, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    job = _job(db_session, member, project)
    _run(db_session, client, NOW)
    assert job.state is ComputeJobState.QUEUED and job.state_reason == "Waiting for a free machine."

    provider_settings.update(
        db_session,
        admin,
        "partner",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        machine_hour_microusd=400_000,
        reason="A dearer year.",
    )
    poll(db_session, sites, NOW)
    _run(db_session, client, NOW + timedelta(minutes=1))

    assert _instance(db_session, job).gpu_microusd == 400_000 and job.max_microusd == 400_000


def test_partner_jobs_may_run_thirty_days_and_admins_change_that(db_session, admin, member, project, partner) -> None:  # noqa: F811
    month = 30 * 24 * 60
    job = _job(db_session, member, project, max_runtime_minutes=month)
    with pytest.raises(ValidationFailed) as refused:
        _job(db_session, member, project, max_runtime_minutes=month + 1)
    assert refused.value.errors["max_runtime_minutes"] == "Choose a max runtime of 1 minute to 30 days."

    provider_settings.update(
        db_session,
        admin,
        "partner",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        max_runtime_minutes=2 * 24 * 60,
        reason="Shorter turns.",
    )
    with pytest.raises(ValidationFailed) as refused:
        compute_jobs.change_limits(db_session, member, job=job, now=NOW, max_runtime_minutes=3 * 24 * 60)
    assert "2 days" in refused.value.errors["max_runtime_minutes"]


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
    assert _offers(client, num_gpus=2)[0].interruptible_price * 1_000_000 == RATE  # the machine's price, not a GPU's


def test_no_offers_from_a_machine_the_partner_uses_or_whose_agent_went_quiet(db_session, partner) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW, available=False)
    assert _offers(client) == []

    poll(db_session, sites, NOW)
    clock.now = NOW + timedelta(minutes=3)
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


def test_a_machine_polls_soon_with_a_free_gpu_and_sooner_while_a_job_ends(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    assert poll(db_session, sites, NOW)["poll_seconds"] == 10
    assert poll(db_session, sites, NOW, available=False)["poll_seconds"] == 30
    assert poll(db_session, sites, NOW + timedelta(hours=3))["poll_seconds"] == 30  # outside the site's hours

    poll(db_session, sites, NOW)
    _job(db_session, member, project, num_gpus=2)
    _run(db_session, client, NOW)
    first = poll(db_session, sites, NOW + timedelta(seconds=10))
    running = poll(db_session, sites, NOW + timedelta(seconds=20), jobs=report(first, "running"))
    assert running["poll_seconds"] == 30  # both GPUs are in use
    ended = poll(db_session, sites, NOW + timedelta(seconds=50), jobs=report(first, "exited"))
    assert ended["poll_seconds"] == 5 and ended["stop"]


def test_a_job_that_waited_long_starts_on_the_first_pass_after_a_machine_is_free(
    db_session,  # noqa: F811
    member,  # noqa: F811
    project,  # noqa: F811
    partner,
) -> None:
    sites, clock, client = partner
    pacer = SearchPacer()  # the worker's: at providers with a search quota, the job would be up to 15 minutes late
    job = _job(db_session, member, project)
    for minute in range(20):
        _run(db_session, client, NOW + timedelta(minutes=minute), pacer=pacer)
    assert job.state is ComputeJobState.QUEUED

    free = NOW + timedelta(minutes=19, seconds=10)
    poll(db_session, sites, free)
    _run(db_session, client, free + timedelta(seconds=1), pacer=pacer)
    assert job.state is not ComputeJobState.QUEUED

    another = _job(db_session, member, project)
    _run(db_session, client, free + timedelta(seconds=5), pacer=pacer)
    assert another.state is not ComputeJobState.QUEUED


def test_a_job_that_ends_asks_for_a_pass_only_while_another_waits(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    asked: list[int] = []
    done, _, first = _running(db_session, member, project, partner)
    at = NOW + timedelta(minutes=2)

    def says(seconds: int, jobs: list[dict]) -> int:
        """How many passes the agent's poll asked for."""
        before = len(asked)
        poll(db_session, sites, at + timedelta(seconds=seconds), jobs=jobs, freed=lambda: asked.append(seconds))
        return len(asked) - before

    waiting = _job(db_session, member, project, num_gpus=2)
    assert says(0, report(first, "running")) == 0
    compute_jobs.cancel_job(db_session, member, job=done, now=at)  # it is over for Krater, and not queued again
    assert says(5, report(first, "exited")) == 1
    assert says(10, report(first, "exited")) == 0  # the same ending again
    _run(db_session, client, at + timedelta(seconds=11))
    assert waiting.state is ComputeJobState.QUEUED  # its GPUs are held until the agent leaves the job out
    assert says(15, []) == 1
    assert says(20, []) == 0
    _run(db_session, client, at + timedelta(seconds=21))
    assert waiting.state is not ComputeJobState.QUEUED

    second = poll(db_session, sites, at + timedelta(seconds=25))
    assert says(30, report(second, "running")) == 0
    assert says(35, report(second, "exited")) == 0  # nothing waits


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


def _agent_says(spare: int, free_gpus: int) -> int:
    """`disk_free_gb` as `Agent.request` works it out (runner/agent.go), with `spare` GB left for jobs and images."""
    return max(spare - max(free_gpus, 1) * 30, spare // 2)


def test_a_job_on_all_gpus_gets_the_image_room_of_the_others(db_session, partner) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW, disk_free_gb=_agent_says(119, 2))  # 59

    assert _offers(client, num_gpus=1, disk_gb=64) == []
    assert len(_offers(client, num_gpus=2, disk_gb=64)) == 1
    assert len(_offers(client, num_gpus=2, disk_gb=88)) == 1  # 118, less one image
    assert _offers(client, num_gpus=2, disk_gb=89) == []
    # A cluster's job gets the whole machine, also when it asks for one GPU.
    query = OfferQuery(rental_type="bid", gpu_names=("RTX 3090",), num_gpus=1, disk_gb=88)
    assert len(client.cluster_machines(query)) == 1
    assert client.cluster_machines(dataclasses.replace(query, disk_gb=89)) == []


def test_a_machine_that_says_it_has_no_disk_gets_no_job_however_many_gpus_it_has(db_session, partner) -> None:
    sites, clock, client = partner
    poll(db_session, sites, NOW, gpus=8, disk_free_gb=0)  # also what it says while it takes no new jobs

    assert _offers(client, num_gpus=8, disk_gb=1) == []


def test_krater_never_counts_more_disk_than_the_agent_accepts() -> None:
    for gpus in (1, 2, 4, 8):
        for free in range(gpus + 1):
            for spare in range(0, 700):
                machine = PartnerMachine(num_gpus=gpus, disk_free_gb=_agent_says(spare, free))
                for wanted in range(1, free + 1):
                    # Room for its own image and for one on each GPU that stays free, or half as for one GPU today.
                    most = max(spare - 30 * (free - wanted + 1), spare // 2)
                    usable = usable_disk_gb(machine, wanted)
                    assert machine.disk_free_gb <= usable <= most, (gpus, free, spare, wanted)
    assert usable_disk_gb(PartnerMachine(num_gpus=2, disk_free_gb=None), 2) is None


def test_two_jobs_at_once_never_get_more_than_the_disk(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW, gpus=4, disk_free_gb=_agent_says(300, 4))  # 180
    _job(db_session, member, project, num_gpus=2, disk_gb=200)
    _run(db_session, client, NOW)  # the agent hasn't heard of it when the next one comes

    assert _offers(client, num_gpus=2, disk_gb=11) == []  # 300 less 200, and an image for each and for the free GPUs
    assert len(_offers(client, num_gpus=2, disk_gb=10)) == 1


@pytest.mark.parametrize("words", NO_DISK)
def test_a_full_disk_uses_up_no_tries_and_the_machine_rests(db_session, member, project, partner, words) -> None:  # noqa: F811
    sites, clock, client = partner
    job = _job(db_session, member, project, disk_gb=100)
    at = NOW - timedelta(hours=5)
    for _ in range(scheduler.MAX_UNSTARTED_ENDS + 1):
        poll(db_session, sites, at)
        _run(db_session, client, at)
        assert job.state is ComputeJobState.STARTING, job.state_reason
        at += timedelta(seconds=10)
        given = poll(db_session, sites, at)
        poll(db_session, sites, at, jobs=report(given, "interrupted", words))
        _run(db_session, client, at)
        assert job.state is ComputeJobState.QUEUED
        poll(db_session, sites, at)
        # It gets neither this job nor a larger one again at once, but still one that needs less.
        assert _offers(client, disk_gb=100) == [] and _offers(client, disk_gb=200) == []
        assert len(_offers(client, disk_gb=99)) == 1
        at += NO_DISK_FOR


def test_a_job_that_waits_for_disk_says_so_without_naming_a_machine(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    for machine, disk in (("m-1", 40), ("m-2", 45), ("m-3", 0), ("m-4", None)):
        poll(db_session, sites, NOW, machine=machine, disk_free_gb=disk)
    db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == "m-4")).one().available = False
    poll(db_session, sites, NOW, machine="other", disk_free_gb=10, gpus=1)
    job = _job(db_session, member, project, num_gpus=2, disk_gb=64)

    _run(db_session, client, NOW)
    assert job.state_reason == (
        "Waiting for a free machine. 2 more are online but have too little free disk (64 GB needed). "
        "1 more is online but takes no new jobs right now."
    )
    found = partner_usage.without_disk(db_session, job, now=NOW)
    assert [(machine.machine_key, disk) for machine, disk in found] == [("m-1", 50), ("m-2", 60), ("m-3", 0)]

    poll(db_session, sites, NOW, machine="m-1", disk_free_gb=64)
    _run(db_session, client, NOW)
    assert job.state is ComputeJobState.STARTING


def test_a_job_that_waits_for_a_busy_machine_says_nothing_of_disk(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW, disk_free_gb=100)
    _job(db_session, member, project, num_gpus=2, disk_gb=64)
    _run(db_session, client, NOW)
    waits = _job(db_session, member, project, num_gpus=1, disk_gb=64)

    _run(db_session, client, NOW)
    assert waits.state_reason == "Waiting for a free machine."


IMAGE, GIB = "a" * 64, 1024**3
THEIRS = "44444444-4444-4444-4444-444444444444"


def _figures(free: int, *, left: dict | None = None, here: tuple = (), images: tuple = ()) -> dict:
    """What an agent from 1.4.0 says of its disk, with the figure for an older Krater, which must no longer count."""
    disk = {"free_gb": free, "shared_gb": 50, "shared_left_gb": left or {}}
    return {"disk": {**disk, "projects_here": list(here), "images_in_use": list(images)}, "disk_free_gb": 1}


def _most(client, **query) -> int:
    """The most disk that a job may ask for."""
    fits, not_ = 0, 400
    while not_ - fits > 1:
        middle = (fits + not_) // 2
        fits, not_ = (middle, not_) if _offers(client, disk_gb=middle, **query) else (fits, middle)
    return fits


def test_a_job_is_counted_by_what_it_needs_on_that_machine(db_session, partner) -> None:
    sites, clock, client = partner
    image = {"sif_sha256": IMAGE, "sif_bytes": 2 * GIB - 5}
    poll(db_session, sites, NOW, **_figures(200))
    assert _most(client) == 200 - 50 - 30  # nothing is known of the job
    assert _most(client, project_id=THEIRS, **image) == 200 - 50 - 2
    assert _most(client, project_id=THEIRS, sif_sha256=IMAGE) == 200 - 50 - 30  # an image of unknown size
    assert _most(client, num_gpus=2, project_id=THEIRS, **image) == 200 - 50 - 2  # one image on two GPUs too

    poll(db_session, sites, NOW, **_figures(200, left={THEIRS: 18}, images=(IMAGE,)))
    assert _most(client, project_id=THEIRS, **image) == 200 - 18
    assert _most(client, project_id="55555555-5555-5555-5555-555555555555", **image) == 200 - 50

    poll(db_session, sites, NOW, **_figures(200, here=(THEIRS,)))
    assert _most(client, project_id=THEIRS, **image) == 200 - 2  # a job of the project is there

    poll(db_session, sites, NOW, disk_free_gb=0)  # it takes no new job, and says no figures
    assert _most(client, project_id=THEIRS, **image) == 0
    poll(db_session, sites, NOW, disk_free_gb=70)  # an older agent again
    assert _most(client) == 70


def test_a_shared_folder_that_filled_up_leaves_less_for_the_next_job(db_session, partner) -> None:
    sites, clock, client = partner
    image = {"sif_sha256": IMAGE, "sif_bytes": 2 * GIB}
    most = []
    # 200 GB free with 10 GB in the folder; a job then filled it, and the files are off the free disk.
    for held in (10, 50):
        poll(db_session, sites, NOW, **_figures(210 - held, left={THEIRS: 50 - held}))
        most.append((_most(client, project_id=THEIRS, **image), _most(client, **image)))
    # The project itself loses nothing, and another one what the folder took.
    assert most == [(158, 148), (158, 108)]


@pytest.mark.parametrize("bad", [None, [], {"free_gb": 200}, {"free_gb": "200", "shared_gb": 0}, {"free_gb": -1}])
def test_figures_that_krater_cant_read_leave_the_old_one(db_session, partner, bad) -> None:
    sites, clock, client = partner
    rest = {"shared_gb": 0, "shared_left_gb": {}, "projects_here": [], "images_in_use": []}
    if isinstance(bad, dict) and "shared_gb" not in bad and bad["free_gb"] != 200:
        bad = {**rest, **bad}
    poll(db_session, sites, NOW, disk=bad, disk_free_gb=70)

    assert db_session.scalars(sa.select(PartnerMachine)).one().disk is None
    assert _most(client) == 70


def test_two_jobs_at_once_count_with_all_that_they_need(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW, **_figures(300, left={str(project.id): 20}))
    _job(db_session, member, project, disk_gb=100)
    _run(db_session, client, NOW)  # its image is of unknown size, and once it is there it may empty the folder
    left = {"sif_sha256": IMAGE, "sif_bytes": 7 * GIB}
    assert _most(client, project_id=str(project.id), **left) == 120 - 7  # they share the project's folder
    assert _most(client, project_id=THEIRS, **left) == 120 - 7 - 50

    assignment = db_session.scalars(sa.select(PartnerAssignment)).one()
    assignment.launch = {**assignment.launch, "sif_sha256": IMAGE, "sif_bytes": 7 * GIB}
    db_session.flush()
    assert _most(client, project_id=str(project.id), **left) == 300 - 100 - 50 - 7  # and here the image too
    # Ended after the agent got it, and before it said so: it may still take all that.
    poll(db_session, sites, NOW, **_figures(300, left={str(project.id): 20}))
    client.destroy_instance(str(assignment.id))
    assert _most(client, project_id=str(project.id), **left) == 300 - 100 - 50 - 7


def test_the_scheduler_counts_a_jobs_own_image_and_project(db_session, member, project, partner) -> None:  # noqa: F811
    sites, clock, client = partner
    poll(db_session, sites, NOW, **_figures(96, left={str(project.id): 0}))
    job = _job(db_session, member, project, num_gpus=2, disk_gb=67)
    _run(db_session, client, NOW)
    assert job.state is ComputeJobState.QUEUED and "1 more is online but has too little" in job.state_reason
    [(_, disk)] = partner_usage.without_disk(db_session, job, now=NOW)
    assert disk == 66

    poll(db_session, sites, NOW, **_figures(97, left={str(project.id): 0}))
    _run(db_session, client, NOW)
    assert job.state is ComputeJobState.STARTING


def test_other_providers_searches_stay_shared_between_projects() -> None:
    assert providers.registered()["partner"].clusters and not providers.registered()["vast"].clusters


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
