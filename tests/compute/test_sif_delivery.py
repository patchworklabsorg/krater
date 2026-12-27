"""How a job's SIF gets to a partner machine: the assignment names it, each poll answer holds a fresh link to it, and
a machine gets the time to download it (docs/compute/partner.md "The job's image")."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import scheduler, sif
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ImageImport,
    PartnerAssignment,
    PartnerMachine,
)
from krater.models.image_import import IMPORT_PENDING, IMPORT_READY
from krater.partner import agent
from krater.storage import StorageUnavailableError
from tests.compute.test_partner_provider import NOW, RUNNER_SHA, _instance, _job, _run, partner  # noqa: F401
from tests.partner.support import STORE, Clock, make_client, make_sites, poll, report

DIGEST = "sha256:" + "d" * 64


@pytest.fixture
def always(db_session, partner):  # noqa: F811
    """`partner`, with a site that is always open."""
    every = {"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "start": "00:00", "end": "00:00"}
    sites, clock = make_sites(windows=[every]), Clock(NOW)
    return sites, clock, make_client(db_session, sites, clock)


MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)


def _sif_job(db_session, member, project, *, state=IMPORT_READY, sha="a" * 64, digest=DIGEST, **spec):
    job = _job(db_session, member, project, **spec)
    row = ImageImport(
        project_id=project.id, source_digest=digest, source_image=job.image, state=state, needs_sif=True, created_at=NOW
    )
    if state == IMPORT_READY:
        row.sif_key, row.sif_sha256, row.sif_bytes = f"images/{project.id}/{'d' * 64}/{sha}.sif", sha, 7_340_032_000
    db_session.add(row)
    db_session.flush()
    job.image_import = row
    db_session.flush()
    return job


def _started(db_session, member, project, partner, **spec):  # noqa: F811
    """A SIF job given to `m-1`, and the poll answer that first hands it out."""
    sites, _, client = partner
    poll(db_session, sites, NOW)
    job = _sif_job(db_session, member, project, **spec)
    _run(db_session, client, NOW)
    return job, poll(db_session, sites, NOW + timedelta(seconds=30))


# -- Which SIF -------------------------------------------------------------------------------------------------------


def test_a_jobs_sif_is_its_ready_imports(db_session, member, project, always) -> None:
    job = _sif_job(db_session, member, project)
    assert sif.for_job(job) == sif.Sif(key=job.image_import.sif_key, sha256="a" * 64, bytes=7_340_032_000)
    pending = _sif_job(db_session, member, project, state=IMPORT_PENDING, digest="sha256:" + "e" * 64)
    assert sif.for_job(pending) is None
    assert sif.for_job(_job(db_session, member, project)) is None


# -- The link ----------------------------------------------------------------------------------------------------------


def test_the_poll_answer_holds_the_sif_and_a_fresh_short_link(db_session, member, project, always) -> None:
    sites, _, _ = always
    job, first = _started(db_session, member, project, always)

    [given] = first["jobs"]
    key = job.image_import.sif_key
    assert given["runner_sha256"] == RUNNER_SHA
    assert given["sif"] == {
        "sha256": "a" * 64,
        "bytes": 7_340_032_000,
        "url": f"fake://krater-storage/{key}?expires=300",
        "url_expires_at": (NOW + timedelta(seconds=330)).isoformat(),
    }
    assert "sif_key" not in given and "sif_sha256" not in given

    # Still downloading: the next answer has a new link. Running: none, but still the checksum.
    [again] = poll(db_session, sites, NOW + 2 * MINUTE, jobs=report(first, "starting"))["jobs"]
    assert again["sif"]["url_expires_at"] == (NOW + timedelta(minutes=7)).isoformat()
    [running] = poll(db_session, sites, NOW + 3 * MINUTE, jobs=report(first, "running"))["jobs"]
    assert running["sif"] == {"sha256": "a" * 64, "bytes": 7_340_032_000, "url": None, "url_expires_at": None}


def test_the_link_is_never_stored_or_logged(db_session, member, project, always, monkeypatch) -> None:
    logged = []
    for level in ("info", "warning", "error", "exception"):
        monkeypatch.setattr(agent.logger, level, lambda text, *args: logged.append(text % args))
    _started(db_session, member, project, always)

    row = db_session.scalar(sa.select(PartnerAssignment))
    assert "expires=" not in json.dumps([row.launch, row.launch_env]) + "".join(logged)


def test_a_site_gets_a_link_only_for_its_own_live_jobs(db_session, member, project, always) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)

    # Another machine that names the job, and the same machine once the job ended.
    other = poll(db_session, sites, NOW + MINUTE, machine="m-2", jobs=report(first, "starting"))
    assert other["jobs"] == []
    client.destroy_instance(_instance(db_session, job).provider_instance_id)
    ended = poll(db_session, sites, NOW + MINUTE, jobs=report(first, "starting"))
    assert ended["jobs"] == []
    assert "images/" not in json.dumps([other, ended])


def test_a_job_without_a_sif_says_so(db_session, member, project, always) -> None:
    sites, _, client = always
    poll(db_session, sites, NOW)
    _job(db_session, member, project)
    _run(db_session, client, NOW)

    [given] = poll(db_session, sites, NOW + MINUTE)["jobs"]
    assert given["sif"] is None


def test_storage_that_cant_sign_a_link_doesnt_stop_the_poll(
    db_session,
    member,
    project,
    always,
    monkeypatch,
) -> None:
    sites, _, _ = always
    _, first = _started(db_session, member, project, always)

    def broken(key, *, expires):
        raise StorageUnavailableError("down")

    monkeypatch.setattr(STORE, "presign_download", broken)
    [given] = poll(db_session, sites, NOW + MINUTE, jobs=report(first, "starting"))["jobs"]
    assert given["sif"]["url"] is None and given["sif"]["sha256"] == "a" * 64


# -- The time to download ----------------------------------------------------------------------------------------------


def _download(db_session, sites, client, answer, start, until, **more):
    """The agent on `m-1` polls, and the scheduler runs, every four minutes while the SIF downloads."""
    now = start
    while now < until:
        poll(db_session, sites, now, jobs=report(answer, "starting"), **more)
        _run(db_session, client, now)
        now += 4 * MINUTE


def test_a_slow_download_gets_three_hours_and_the_member_sees_it(db_session, member, project, always) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)

    _download(db_session, sites, client, first, NOW + MINUTE, NOW + timedelta(hours=2, minutes=50))

    row = _instance(db_session, job)
    assert job.state is ComputeJobState.STARTING and job.state_reason == "Downloading the image."
    assert row.run_seconds == 0 and row.accrued_microusd == 0  # neither its runtime nor its cost has started
    poll(db_session, sites, NOW + timedelta(hours=2, minutes=55), jobs=report(first, "running"))
    _run(db_session, client, NOW + timedelta(hours=2, minutes=55))
    assert job.state is ComputeJobState.RUNNING and job.state_reason is None


def test_a_download_over_the_limit_moves_the_job_once_then_fails_it(db_session, member, project, always) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)
    slow = _instance(db_session, job)
    _download(db_session, sites, client, first, NOW + MINUTE, NOW + 3 * HOUR)

    late = NOW + 3 * HOUR
    poll(db_session, sites, late, jobs=report(first, "starting"))
    poll(db_session, sites, late, machine="m-2")
    _run(db_session, client, late)
    assert slow.state is ComputeInstanceState.DESTROYED and slow.destroy_reason == scheduler.FETCH_TOO_SLOW
    # On another machine, in the same pass.
    [row] = [each for each in job.instances if each.id != slow.id]
    assert job.state is ComputeJobState.STARTING and row.provider_machine_id.endswith("/m-2")

    second = poll(db_session, sites, late + MINUTE, machine="m-2")
    _download(db_session, sites, client, second, late + MINUTE, late + 3 * HOUR, machine="m-2")
    poll(db_session, sites, late + 3 * HOUR, machine="m-2", jobs=report(second, "starting"))
    _run(db_session, client, late + 3 * HOUR)
    assert job.state is ComputeJobState.FAILED
    assert job.state_reason == (
        "The image download took too long: 2 tries didn't finish within 3 hours each. A smaller image starts faster."
    )
    kinds = list(db_session.scalars(sa.select(ComputeEvent.kind).where(ComputeEvent.job_id == job.id)))
    assert kinds.count("download_too_slow") == 2


def test_with_no_other_machine_the_job_tries_the_same_one_again(db_session, member, project, always) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)
    _download(db_session, sites, client, first, NOW + MINUTE, NOW + 3 * HOUR)
    late = NOW + 3 * HOUR
    poll(db_session, sites, late, jobs=report(first, "starting"))
    _run(db_session, client, late)

    poll(db_session, sites, late + MINUTE)
    _run(db_session, client, late + MINUTE)

    assert job.state is ComputeJobState.STARTING and len(job.instances) == 2


def test_an_agent_that_never_starts_on_the_job_gets_the_usual_half_hour(db_session, member, project, always) -> None:
    sites, _, client = always
    job, _ = _started(db_session, member, project, always)

    poll(db_session, sites, NOW + 30 * MINUTE)
    _run(db_session, client, NOW + 30 * MINUTE)

    assert job.state is ComputeJobState.FAILED and "didn't start within 30 minutes" in job.state_reason


def test_a_machine_that_goes_silent_while_downloading_is_lost_after_five_minutes(
    db_session,
    member,
    project,
    always,
) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)
    poll(db_session, sites, NOW + MINUTE, jobs=report(first, "starting"))

    _run(db_session, client, NOW + 6 * MINUTE)

    assert _instance(db_session, job).destroy_reason == scheduler.ENDED_BY_PROVIDER


@pytest.mark.parametrize("phase", ["starting", "running"])
def test_the_windows_end_still_wins_over_a_download(db_session, member, project, partner, phase) -> None:  # noqa: F811
    sites, _, client = partner  # open until 14:00 UTC
    job, first = _started(db_session, member, project, partner)
    closes = NOW.replace(hour=14, minute=0)

    poll(db_session, sites, closes, jobs=report(first, phase))
    _run(db_session, client, closes)

    assert _instance(db_session, job).destroy_reason == scheduler.ENDED_BY_PROVIDER


def test_only_partner_compute_has_the_longer_limit() -> None:
    from krater import providers

    limits = {info.name: info.fetch_limit for info in providers.registered().values()}
    assert limits.pop("partner") == 3 * HOUR
    assert set(limits.values()) == {scheduler.PROVISION_TIMEOUT}


# -- A download that never gets the job to run -------------------------------------------------------------------------


def test_a_job_the_agent_lost_is_moved_at_once_but_not_after_one_poll(db_session, member, project, always) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)
    _download(db_session, sites, client, first, NOW + MINUTE, NOW + HOUR)
    poll(db_session, sites, NOW + HOUR, jobs=report(first, "starting"))

    poll(db_session, sites, NOW + HOUR + MINUTE)
    _run(db_session, client, NOW + HOUR + MINUTE)
    assert job.state is ComputeJobState.STARTING
    poll(db_session, sites, NOW + HOUR + 1.5 * MINUTE, jobs=report(first, "starting"))  # it was one late answer
    poll(db_session, sites, NOW + HOUR + 2 * MINUTE)
    late = NOW + HOUR + 3 * MINUTE
    answer = poll(db_session, sites, late)
    assert answer["jobs"] == []
    lost = _instance(db_session, job)
    _run(db_session, client, late)

    assert lost.destroy_reason == scheduler.ENDED_BY_PROVIDER and job.is_active
    # Reported after all: the agent is told to stop it.
    assert poll(db_session, sites, late + MINUTE, jobs=report(first, "starting"))["stop"] == [first["jobs"][0]["id"]]


@pytest.mark.parametrize("assigned_before", [False, True])
def test_a_lost_job_reported_again_holds_its_gpus_until_it_is_gone(
    db_session, member, project, always, assigned_before
) -> None:
    sites, _, client = always
    job = _sif_job(db_session, member, project)
    poll(db_session, sites, NOW, gpus=1)
    _run(db_session, client, NOW)
    first = poll(db_session, sites, NOW + MINUTE, gpus=1)
    poll(db_session, sites, NOW + MINUTE, gpus=1, jobs=report(first, "starting"))
    poll(db_session, sites, NOW + 2 * MINUTE, gpus=1)
    poll(db_session, sites, NOW + 3 * MINUTE, gpus=1)
    _run(db_session, client, NOW + 3 * MINUTE)
    old = db_session.get(PartnerAssignment, uuid.UUID(first["jobs"][0]["id"]))
    assert old.ended_at is not None and job.state is ComputeJobState.QUEUED
    poll(db_session, sites, NOW + 4 * MINUTE, gpus=1)
    assert old.released_at is not None
    if assigned_before:  # the next job got the GPU while it looked free
        _run(db_session, client, NOW + 4 * MINUTE)
        assert job.state is ComputeJobState.STARTING

    # The agent finds the job after all: it still runs on the GPU.
    for minute in (5, 6):
        answer = poll(db_session, sites, NOW + minute * MINUTE, gpus=1, jobs=report(first, "starting"))
        _run(db_session, client, NOW + minute * MINUTE)
        assert answer["stop"] == [str(old.id)] and answer["jobs"] == []
        assert old.released_at is None
        assert job.state is (ComputeJobState.STARTING if assigned_before else ComputeJobState.QUEUED)

    # Gone: the next job gets the GPU.
    poll(db_session, sites, NOW + 7 * MINUTE, gpus=1)
    assert old.released_at is not None
    _run(db_session, client, NOW + 7 * MINUTE)
    [given] = poll(db_session, sites, NOW + 8 * MINUTE, gpus=1)["jobs"]
    assert given["id"] != str(old.id) and given["gpu_indexes"] == [0] and "env" in given


def test_two_polls_in_quick_succession_dont_lose_a_job(db_session, member, project, always) -> None:
    sites, _, _ = always
    _, first = _started(db_session, member, project, always)
    at = NOW + MINUTE
    poll(db_session, sites, at, jobs=report(first, "starting"))

    for seconds in (5, 10, 15):
        answer = poll(db_session, sites, at + timedelta(seconds=seconds))

    assert len(answer["jobs"]) == 1


def test_a_lost_running_job_moves_too(db_session, member, project, always) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)
    poll(db_session, sites, NOW + MINUTE, jobs=report(first, "running"))
    _run(db_session, client, NOW + MINUTE)
    for minute in (2, 3):
        poll(db_session, sites, NOW + minute * MINUTE)
    lost = _instance(db_session, job)

    _run(db_session, client, NOW + 3 * MINUTE)

    assert lost.destroy_reason == scheduler.ENDED_BY_PROVIDER and job.is_active


def test_slow_downloads_count_only_since_the_job_last_ran(db_session, member, project, always) -> None:
    sites, _, client = always
    job, _ = _started(db_session, member, project, always)
    old = _instance(db_session, job)
    old.state, old.destroy_reason, old.destroyed_at = ComputeInstanceState.DESTROYED, scheduler.FETCH_TOO_SLOW, NOW
    client.destroy_instance(old.provider_instance_id)
    scheduler._requeue(db_session, job, "slow", now=NOW)
    poll(db_session, sites, NOW + MINUTE)
    # It ran on the second machine, and moved.
    _run(db_session, client, NOW + MINUTE)
    ran = _instance(db_session, job)
    assert ran.id != old.id
    ran.runner_starts = 1
    ran.state, ran.destroy_reason, ran.destroyed_at = (
        ComputeInstanceState.DESTROYED,
        scheduler.ENDED_BY_PROVIDER,
        NOW,
    )
    client.destroy_instance(ran.provider_instance_id)
    scheduler._requeue(db_session, job, "moved", now=NOW)

    start = NOW + 2 * MINUTE
    poll(db_session, sites, start)
    _run(db_session, client, start)
    third = _instance(db_session, job)
    given = poll(db_session, sites, start + MINUTE)
    poll(db_session, sites, start + 3 * HOUR, jobs=report(given, "starting"))
    _run(db_session, client, start + 3 * HOUR)

    assert third.destroy_reason == scheduler.FETCH_TOO_SLOW
    assert job.state is not ComputeJobState.FAILED  # it gets its second try


def _end(db_session, sites, client, job, at, how) -> None:
    """The job's attempt on `m-1` (one GPU), started at `at`, ends before its runner starts."""
    poll(db_session, sites, at, gpus=1)
    _run(db_session, client, at)
    assert job.state is ComputeJobState.STARTING, job.state_reason
    given = poll(db_session, sites, at + MINUTE, gpus=1)
    poll(db_session, sites, at + MINUTE, gpus=1, jobs=report(given, how))
    _run(db_session, client, at + MINUTE)


def test_a_job_whose_machines_keep_giving_it_back_fails(db_session, member, project, always) -> None:
    sites, _, client = always
    job = _sif_job(db_session, member, project)

    for attempt in range(scheduler.MAX_UNSTARTED_ENDS):
        assert job.state is ComputeJobState.QUEUED
        _end(db_session, sites, client, job, NOW + 5 * attempt * MINUTE, "interrupted")

    assert job.state is ComputeJobState.FAILED and len(job.instances) == scheduler.MAX_UNSTARTED_ENDS == 4
    assert "4 machines in a row" in job.state_reason and "gave the job back" in job.state_reason


def test_a_release_to_staging_during_the_download_never_fails_the_job(db_session, member, project, always) -> None:
    sites, _, client = always
    job = _sif_job(db_session, member, project)
    for attempt in range(scheduler.MAX_UNSTARTED_ENDS - 1):
        _end(db_session, sites, client, job, NOW + 5 * attempt * MINUTE, "interrupted")
    start = NOW + 20 * MINUTE
    poll(db_session, sites, start, gpus=1, loan="home")
    _run(db_session, client, start)
    running = report(poll(db_session, sites, start + MINUTE, gpus=1, loan="home"), "starting")
    poll(db_session, sites, start + MINUTE, gpus=1, jobs=running, loan="home")
    machine = db_session.scalars(sa.select(PartnerMachine)).one()
    machine.lend_kind, machine.lend_at = "forced", start + MINUTE
    db_session.flush()

    _run(db_session, client, start + MINUTE)

    assert job.state is ComputeJobState.QUEUED, job.state_reason
    assert job.instances[-1].destroy_reason == scheduler.NEEDED_ELSEWHERE


@pytest.mark.parametrize(
    ("phase", "after", "reason", "said"),
    [
        ("starting", 3 * HOUR, scheduler.FETCH_TOO_SLOW, "download took over 3 hours"),
        ("running", 30 * MINUTE, scheduler.RUNNER_NOT_STARTED, "runner didn't start"),
    ],
)
def test_the_fourth_ending_fails_the_job_however_it_ends(
    db_session, member, project, always, phase, after, reason, said
) -> None:
    sites, _, client = always
    job = _sif_job(db_session, member, project)
    for attempt in range(scheduler.MAX_UNSTARTED_ENDS - 1):
        _end(db_session, sites, client, job, NOW + 5 * attempt * MINUTE, "interrupted")
    start = NOW + 20 * MINUTE
    poll(db_session, sites, start, gpus=1)
    _run(db_session, client, start)
    given = poll(db_session, sites, start + MINUTE, gpus=1)

    now = start + MINUTE
    while now <= start + after + MINUTE and job.is_active:
        poll(db_session, sites, now, gpus=1, jobs=report(given, phase))
        _run(db_session, client, now)
        now += MINUTE if phase == "running" else 4 * MINUTE

    assert job.state is ComputeJobState.FAILED, job.state_reason
    assert len(job.instances) == scheduler.MAX_UNSTARTED_ENDS
    assert job.instances[-1].destroy_reason == reason
    assert "4 machines in a row" in job.state_reason and said in job.state_reason


def test_attempts_that_ran_dont_count_towards_that(db_session, member, project, always) -> None:
    sites, _, client = always
    job = _sif_job(db_session, member, project)

    for attempt in range(7):
        _end(db_session, sites, client, job, NOW + 5 * attempt * MINUTE, "interrupted")
        if attempt == 2:
            _instance(db_session, job).runner_starts = 1
            db_session.flush()
        assert job.state is (ComputeJobState.FAILED if attempt == 6 else ComputeJobState.QUEUED)


def test_a_download_longer_than_the_window_fails_after_a_few_days(db_session, member, project, partner) -> None:  # noqa: F811
    sites, _, client = partner  # open 06:00 to 14:00 UTC
    job = _sif_job(db_session, member, project)
    for day in range(scheduler.MAX_UNSTARTED_ENDS):
        start = NOW + timedelta(days=day)
        poll(db_session, sites, start)
        _run(db_session, client, start)
        assert job.state is ComputeJobState.STARTING, job.state_reason
        given = poll(db_session, sites, start + MINUTE)
        poll(db_session, sites, start + timedelta(minutes=115), jobs=report(given, "starting"))
        _run(db_session, client, start + timedelta(minutes=115))
        poll(db_session, sites, start + timedelta(hours=3))  # stopped it

    assert job.state is ComputeJobState.FAILED
    assert "free time ended" in job.state_reason


def test_a_machine_taken_back_before_the_agent_took_the_job_up_doesnt_count(
    db_session,
    member,
    project,
    always,
) -> None:
    sites, _, client = always
    job = _sif_job(db_session, member, project)

    for attempt in range(scheduler.MAX_UNSTARTED_ENDS + 2):
        at = NOW + 5 * attempt * MINUTE
        poll(db_session, sites, at)
        _run(db_session, client, at)
        assert job.state is ComputeJobState.STARTING, job.state_reason
        poll(db_session, sites, at + MINUTE, available=False)
        _run(db_session, client, at + MINUTE)
        assert job.state is ComputeJobState.QUEUED

    # One that was downloading counts as the first.
    at += 5 * MINUTE
    poll(db_session, sites, at)
    _run(db_session, client, at)
    given = poll(db_session, sites, at + MINUTE)
    poll(db_session, sites, at + MINUTE, jobs=report(given, "starting"), available=False)
    _run(db_session, client, at + MINUTE)
    assert job.state is ComputeJobState.QUEUED


# -- Which machine next ------------------------------------------------------------------------------------------------


def _mark_slow(db_session, job, *, machine=None, at=NOW) -> None:
    row = _instance(db_session, job)
    row.state, row.destroy_reason = ComputeInstanceState.DESTROYED, scheduler.FETCH_TOO_SLOW
    row.destroy_requested_at = row.destroyed_at = at
    if machine is not None:
        row.provider_machine_id = machine
    db_session.flush()


def test_a_slow_machine_comes_last_for_every_job_for_a_while(db_session, member, project, always) -> None:
    sites, _, client = always
    slow, first = _started(db_session, member, project, always)
    _mark_slow(db_session, slow)
    client.destroy_instance(first["jobs"][0]["id"])
    scheduler._finish(slow, ComputeJobState.FAILED, "slow", now=NOW)
    poll(db_session, sites, NOW + MINUTE)
    poll(db_session, sites, NOW + MINUTE, machine="m-9", gpus=1)

    other = _job(db_session, member, project)
    _run(db_session, client, NOW + MINUTE)
    assert _instance(db_session, other).provider_machine_id.endswith("/m-9")

    third = _job(db_session, member, project)  # only the slow machine has a GPU left
    _run(db_session, client, NOW + MINUTE)
    assert _instance(db_session, third).provider_machine_id.endswith("/m-1")


def test_a_retry_prefers_another_site(db_session, member, project, always) -> None:
    from krater.partner.sites import parse
    from tests.partner.support import TOKEN, site_entry

    every = [{"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "start": "00:00", "end": "00:00"}]
    token = "another-agent-token-for-tests"
    sites = parse(
        {
            "sites": [
                site_entry(windows=every),
                site_entry(code="PTN-7777", windows=every, token_sha256=hashlib.sha256(token.encode()).hexdigest()),
            ]
        }
    )
    client = make_client(db_session, sites, Clock(NOW))
    job = _sif_job(db_session, member, project)
    poll(db_session, sites, NOW, token=TOKEN)
    _run(db_session, client, NOW)
    client.destroy_instance(_instance(db_session, job).provider_instance_id)
    _mark_slow(db_session, job)
    scheduler._requeue(db_session, job, "slow", now=NOW)
    for machine in ("a-1", "m-2", "z-1"):
        poll(db_session, sites, NOW + MINUTE, machine=machine, token=TOKEN)
    poll(db_session, sites, NOW + MINUTE, machine="m-5", token=token)

    _run(db_session, client, NOW + MINUTE)

    assert _instance(db_session, job).provider_machine_id == "PTN-7777/m-5"


# -- What the machine says can't switch off Krater's own limits --------------------------------------------------------


@pytest.mark.parametrize("ran", [False, True])
def test_a_started_runner_counts_as_running_whatever_the_phase(db_session, member, project, always, ran) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always, max_runtime_minutes=60)
    row = _instance(db_session, job)
    if ran:
        poll(db_session, sites, NOW + MINUTE, jobs=report(first, "running"))
        _run(db_session, client, NOW + MINUTE)
    row.runner_starts, row.runner_started_at = 1, NOW + MINUTE

    now = NOW + 2 * MINUTE
    while now < NOW + 80 * MINUTE and job.is_active:
        row.last_heartbeat_at = now
        poll(db_session, sites, now, jobs=report(first, "starting"))
        _run(db_session, client, now)
        if now == NOW + 2 * MINUTE:
            assert job.state is ComputeJobState.RUNNING and row.state is ComputeInstanceState.RUNNING
        now += 4 * MINUTE

    assert job.state is ComputeJobState.FAILED and "max runtime of 60 minutes" in job.state_reason


def test_starting_after_running_gets_no_new_link(db_session, member, project, always) -> None:
    sites, _, _ = always
    _, first = _started(db_session, member, project, always)
    poll(db_session, sites, NOW + MINUTE, jobs=report(first, "running"))

    [given] = poll(db_session, sites, NOW + 2 * MINUTE, jobs=report(first, "starting"))["jobs"]

    assert given["sif"]["url"] is None


def test_a_job_whose_runner_reported_gets_no_new_link(db_session, member, project, always) -> None:
    sites, _, _ = always
    job, first = _started(db_session, member, project, always)
    _instance(db_session, job).runner_starts = 1
    db_session.flush()

    [given] = poll(db_session, sites, NOW + MINUTE, jobs=report(first, "starting"))["jobs"]

    assert given["sif"]["url"] is None and given["sif"]["sha256"] == "a" * 64


def test_the_runners_checksum_is_the_current_one_until_the_job_runs(db_session, member, project, always) -> None:
    sites, _, _ = always
    _, first = _started(db_session, member, project, always)

    [after] = poll(db_session, sites, NOW + MINUTE, jobs=report(first, "starting"), runner_sha256="e" * 64)["jobs"]
    assert after["runner_sha256"] == "e" * 64  # a deploy during the download
    [running] = poll(db_session, sites, NOW + 2 * MINUTE, jobs=report(first, "running"), runner_sha256="f" * 64)["jobs"]
    assert running["runner_sha256"] == "e" * 64


@pytest.mark.parametrize(
    ("after", "phase"), [(4 * MINUTE, "starting"), (3 * HOUR, "starting"), (4 * MINUTE, "running")]
)
def test_a_members_cancel_during_the_download_keeps_its_reason(
    db_session,
    member,
    project,
    always,
    monkeypatch,
    after,
    phase,
) -> None:
    sites, _, client = always
    job, first = _started(db_session, member, project, always)
    row = _instance(db_session, job)
    if after == 3 * HOUR:
        db_session.add(_copy_as_slow(row))
        db_session.flush()
        db_session.expire(job, ["instances"])
    poll(db_session, sites, NOW + after, jobs=report(first, phase))

    # The cancel lands after the pass read the job, before it acts on it.
    def cancelled_meanwhile(self, *args):
        db_session.execute(
            sa.update(ComputeJob)
            .where(ComputeJob.id == job.id)
            .values(state=ComputeJobState.CANCELLED, state_reason="Cancelled by a member.")
            .execution_options(synchronize_session=False)
        )
        return False

    monkeypatch.setattr(scheduler.Scheduler, "_ending", cancelled_meanwhile)
    _run(db_session, client, NOW + after)

    db_session.refresh(job)
    assert job.state is ComputeJobState.CANCELLED and job.state_reason == "Cancelled by a member."
    assert row.state is ComputeInstanceState.DESTROYED


def _copy_as_slow(row) -> ComputeInstance:
    """An earlier attempt of `row`'s job whose download was too slow."""
    names = {
        column.key
        for column in sa.inspect(ComputeInstance).column_attrs
        if column.key not in ("id", "attempt", "label", "provider_instance_id", "runner_token_hash")
    }
    copy = ComputeInstance(**{name: getattr(row, name) for name in names})
    copy.attempt, copy.label, copy.provider_instance_id = 0, f"{row.label}-old", str(uuid.uuid4())
    copy.state, copy.destroy_reason, copy.destroyed_at = ComputeInstanceState.DESTROYED, scheduler.FETCH_TOO_SLOW, NOW
    return copy
