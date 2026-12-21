"""How a job's SIF gets to a partner machine: the assignment names it, each poll answer holds a fresh link to it, and
a machine gets the time to download it (docs/compute/partner.md "The job's image")."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import scheduler, sif
from krater.models import ComputeEvent, ComputeInstanceState, ComputeJobState, ImageImport, PartnerAssignment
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
