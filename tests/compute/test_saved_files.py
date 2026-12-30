"""A job whose last files didn't reach storage says so, whatever its command answered (`saved_files`)."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import clusters, runner_api
from krater.models import AuditEvent, ComputeClusterState, ComputeEvent, ComputeJobState
from krater.services import compute_jobs, saved_files
from krater.storage import StorageUnavailableError
from tests.compute.test_clusters import _running, fleet, on, partner  # noqa: F401
from tests.compute.test_runner_api import _auth, http, machine, store  # noqa: F401
from tests.compute.test_scheduler import NOW, _pass, _passes, _runner_starts, _running_job

SUCCEEDED, FAILED = ComputeJobState.SUCCEEDED, ComputeJobState.FAILED
END = "2026/12/27 10:00:00 krater-runner: the command exited with code 0\n"
WARNED = (
    "2026/12/27 10:06:00 krater-runner: WARNING: the {} were NOT fully saved; "
    "the job will show as finished but those files are missing from Krater\n"
)
RESTART = (
    "\n[krater: the runner started again on this machine at 2026-12-27 10:00:00 UTC; the lines above are from before]\n"
)


@pytest.fixture
def ends(http, machine, store, db_session, fake):  # noqa: F811
    """Ends the running job with this report, and optionally this stored log. Returns the job."""
    job, row, token = machine

    def end(log: str | None = None, **report):
        _runner_starts(db_session, fake, row, NOW + timedelta(minutes=5))
        if log is not None:
            store.put_bytes(f"projects/{job.project_id}/jobs/{job.id}/logs/attempt-1.log", log.encode())
        answer = http.post("/runner/v1/exit", headers=_auth(token), json={"exit_code": 0, **report})
        assert answer.status_code == 200, answer.text
        return job

    return end


def _text(job) -> str | None:
    found = saved_files.whole_warning(job)
    return found and found.text


# -- 1. The runner says it ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsaved, text",
    [
        ([{"area": "outputs", "files": 2, "bytes": 1536}], "2 output files (1.5 KB) weren't saved."),
        ([{"area": "outputs", "files": 1, "bytes": 1}], "1 output file (1 byte) wasn't saved."),
        ([{"area": "logs"}], "The end of the log wasn't saved."),
        (
            [{"area": "logs"}, {"area": "outputs", "files": 1200}, {"area": "checkpoints"}],
            "Some checkpoint files, 1,200 output files and the end of the log weren't saved.",
        ),
    ],
)
def test_what_the_runner_couldnt_save_is_kept_beside_the_commands_own_result(ends, db_session, unsaved, text) -> None:
    job = ends(unsaved=unsaved)

    assert (job.state, job.exit_code, job.state_reason) == (SUCCEEDED, 0, "Finished.")
    assert _text(job) == text and saved_files.warning(job).certain
    events = db_session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.kind == "files_not_saved")).all()
    assert events == [text]


def test_a_job_that_saved_everything_or_wrote_nothing_has_no_warning(ends) -> None:
    job = ends(unsaved=[])  # with no log stored either: the runner's word counts
    assert job.saved_files == {"state": "saved"} and _text(job) is None


@pytest.mark.parametrize(
    "unsaved",
    [
        [{"area": "../x", "files": 1}],
        [{"area": "outputs", "files": -1, "bytes": "many"}],
        [{"area": "outputs", "files": True}],
        [{"area": "outputs", "files": 10**400}],
        [None, 3],
    ],
)
def test_a_malformed_report_still_ends_the_job(ends, unsaved) -> None:
    job = ends(unsaved=unsaved)
    assert job.state is SUCCEEDED and _text(job) in ("Some files weren't saved.", "Some output files weren't saved.")


def test_a_failed_command_says_it_too(ends) -> None:
    job = ends(exit_code=3, unsaved=[{"area": "checkpoints", "files": 1}])
    assert job.state_reason == "The command exited with code 3." and _text(job) == "1 checkpoint file wasn't saved."


def test_a_stop_at_the_limit_doesnt_say_it_twice(ends) -> None:
    job = ends(exit_code=143, limit_stopped=True, saved=False, unsaved=[{"area": "outputs", "files": 1}])
    assert job.state_reason == "Stopped at its max runtime of 480 minutes."
    assert _text(job) == "1 output file wasn't saved."


# -- 4. Nobody says it -------------------------------------------------------------------------------------------------


def test_a_runner_that_goes_silent_leaves_it_open(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, _ = _running_job(db_session, member, project, client, fake)
    _passes(db_session, client, 6, 50)
    assert job.state is FAILED and "stopped reporting" in job.state_reason
    assert _text(job) == "Its machine didn't say whether its last files were saved, so some may be missing."
    assert saved_files.warning(job).certain is False


def test_a_machine_that_krater_ends_at_the_limit_leaves_it_open(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake, max_runtime_minutes=60)
    now = NOW + timedelta(minutes=76)
    runner_api.heartbeat(db_session, row, {"phase": "saving", "save_seconds": 20}, now=now)
    _pass(db_session, client, now)
    assert job.state is FAILED and saved_files.warning(job) is not None


def test_a_cancelled_job_has_no_warning(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake)
    compute_jobs.cancel_job(db_session, member, job=job, now=NOW + timedelta(minutes=6))
    # Its machine still reports, before it is gone.
    runner_api.report_exit(
        db_session, row, 143, now=NOW + timedelta(minutes=6), files=saved_files.lost([{"area": "outputs"}])
    )
    _pass(db_session, client, NOW + timedelta(minutes=7))
    assert job.state is ComputeJobState.CANCELLED and job.saved_files is None and _text(job) is None


def test_a_job_that_moved_and_finished_elsewhere_has_no_warning(db_session, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake)
    fake.set_status(row.provider_instance_id, "stopped")
    _pass(db_session, client, NOW + timedelta(minutes=6))
    _pass(db_session, client, NOW + timedelta(minutes=37))
    new = max(job.instances, key=lambda each: each.attempt)
    assert new.attempt == 2 and _text(job) is None
    fake.set_status(new.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=38))
    _runner_starts(db_session, fake, new, NOW + timedelta(minutes=38))
    runner_api.report_exit(db_session, new, 0, now=NOW + timedelta(minutes=50), files=dict(saved_files.ALL_SAVED))
    assert job.state is SUCCEEDED and _text(job) is None


def test_a_job_that_never_ran_has_no_warning(db_session, member, project, client, fake) -> None:  # noqa: F811
    from tests.compute.test_scheduler import _submit

    job = _submit(db_session, member, project)
    _pass(db_session, client)
    _pass(db_session, client, NOW + timedelta(minutes=31))
    assert job.state is FAILED and "didn't start" in job.state_reason and _text(job) is None


# -- 5. Older runners --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "log, text",
    [
        (None, "Krater has no log of its last run, so its last files may be missing too."),
        ("", "Krater has no log of its last run, so its last files may be missing too."),
        ("step 1\nstep 2\n", "The end of its log never reached Krater, so its last files may be missing too."),
        # The end before a restart on the same machine isn't this run's.
        (END + RESTART + "step 3\n", "The end of its log never reached Krater, so its last files may be missing too."),
        (END + WARNED.format("outputs"), "Some output files weren't saved."),
        (END + WARNED.format("checkpoints and outputs"), "Some checkpoint files and some output files weren't saved."),
        ("hello\n" + END, None),
        # What the command prints isn't the runner's word, nor is a warning from before a restart.
        ("the outputs were NOT fully saved\n" + END, None),
        (WARNED.format("outputs") + RESTART + END, None),
        # A log at its size limit has no more of the runner's lines: Krater can't tell.
        ("x\n[krater: the output passed 16 MB; the rest isn't saved here]\n", None),
    ],
)
def test_an_older_runners_log_says_what_can_be_known(ends, log, text) -> None:
    job = ends(log=log)
    assert job.state is SUCCEEDED and _text(job) == text


@pytest.mark.parametrize("report", [{"exit_code": 125}, {"exit_code": 125, "setup_error": "no inputs"}])
def test_an_older_runner_whose_command_never_ran_needs_no_log(ends, report) -> None:
    job = ends(**report)
    assert job.state is FAILED and job.saved_files is None


def test_an_older_runner_stopped_at_its_limit_says_only_that_something_is_missing(ends) -> None:
    job = ends(log=END, exit_code=143, limit_stopped=True, saved=False)
    assert _text(job) == "Some files weren't saved."


def test_storage_that_doesnt_answer_neither_holds_up_the_end_nor_warns(ends, store, monkeypatch) -> None:  # noqa: F811
    def broken(*_):
        raise StorageUnavailableError("down")

    monkeypatch.setattr(store, "read_tail", broken)
    job = ends()
    assert job.state is SUCCEEDED and job.saved_files is None


def test_storage_that_hangs_holds_up_the_end_only_briefly(ends, store, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(saved_files, "LOG_CHECK_SECONDS", 0.2)
    monkeypatch.setattr(store, "read_tail", lambda *_: time.sleep(5))
    began = time.monotonic()
    job = ends()
    assert job.state is SUCCEEDED and job.saved_files is None and time.monotonic() - began < 4


# -- A cluster's machines ----------------------------------------------------------------------------------------------


def test_a_cluster_names_the_machines_whose_files_are_missing(db_session, member, project, fleet) -> None:  # noqa: F811
    site, cluster = _running(db_session, member, project, fleet, 3, 0)
    rows = {job.cluster_number: job.instances[-1] for job in cluster.members}
    clusters.end(db_session, cluster, ComputeClusterState.SUCCEEDED, "Finished.", now=site.now)
    runner_api.report_exit(db_session, rows[1], 0, now=site.now, files=dict(saved_files.ALL_SAVED))
    assert _text(cluster.members[0]) is None  # the others are still at it
    for number, size in ((2, 1024), (3, 2048)):
        files = saved_files.lost([{"area": "outputs", "files": number, "bytes": size}])
        runner_api.report_exit(db_session, rows[number], 0, now=site.now, files=files)

    # Every machine's page and every list say the same of the whole job.
    assert {_text(job) for job in cluster.members} == {"On machines 2 and 3, 5 output files (3.0 KB) weren't saved."}
    assert saved_files.warning(cluster.members[0]) is None
    ended = db_session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.kind == "exited")).all()
    assert "Machine 1 saved its results and ended." in ended
    assert "Machine 3 ended. 3 output files (2.0 KB) weren't saved." in ended


def test_a_clusters_machine_that_never_reports_its_files_isnt_a_plain_success(
    db_session,
    member,
    project,
    fleet,  # noqa: F811
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    rows = {job.cluster_number: job.instances[-1] for job in cluster.members}
    clusters.end(db_session, cluster, ComputeClusterState.SUCCEEDED, "Finished.", now=site.now)
    runner_api.report_exit(db_session, rows[1], 0, now=site.now, files=dict(saved_files.ALL_SAVED))
    clusters.settle(db_session, cluster.id, now=site.now + clusters.SAVE_LIMIT)

    assert cluster.members[1].state is SUCCEEDED
    said = saved_files.whole_warning(cluster.members[0])
    assert (said.text, said.certain) == (
        "Krater doesn't know whether the last files of machine 2 were saved, so some may be missing.",
        False,
    )


def test_an_older_runner_in_a_cluster_is_judged_by_its_own_log_and_only_once(
    db_session,
    member,
    project,
    fleet,  # noqa: F811
    store,  # noqa: F811
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    rows = {job.cluster_number: job.instances[-1] for job in cluster.members}
    clusters.end(db_session, cluster, ComputeClusterState.SUCCEEDED, "Finished.", now=site.now)
    first = cluster.members[0]
    folder = f"projects/{first.project_id}/jobs/{first.id}/logs"
    store.put_bytes(f"{folder}/attempt-{rows[1].attempt}.log", END.encode())
    for number in (1, 2, 2):  # the runner sends its report again when the answer got lost
        files = runner_api.exit_files(lambda: store, rows[number], {"exit_code": 0})
        runner_api.report_exit(db_session, rows[number], 0, now=site.now, files=files)
    assert first.saved_files is None
    assert cluster.members[1].saved_files == saved_files.unknown(saved_files.NO_LOG)


def test_a_cancelled_cluster_has_no_warning(db_session, member, project, fleet) -> None:  # noqa: F811
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    compute_jobs.cancel_job(db_session, member, job=cluster.members[1], now=site.now)
    clusters.settle(db_session, cluster.id, now=site.now + clusters.SAVE_LIMIT)
    assert all(job.state is ComputeJobState.CANCELLED for job in cluster.members)
    assert _text(cluster.members[0]) is None


# -- 3. The notice for the project's channel ---------------------------------------------------------------------------


def _notice(db_session) -> dict:
    return db_session.scalars(
        sa.select(AuditEvent.payload).where(AuditEvent.action == compute_jobs.AUDIT_JOB_ENDED)
    ).one()


@pytest.mark.parametrize(
    "unsaved, said", [([], None), ([{"area": "outputs", "files": 2}], "2 output files weren't saved.")]
)
def test_the_notice_of_its_end_carries_it(ends, db_session, client, unsaved, said) -> None:
    ends(unsaved=unsaved)
    db_session.commit()
    from datetime import UTC, datetime

    _pass(db_session, client, datetime.now(UTC))
    assert _notice(db_session).get("unsaved") == said


def test_the_notice_of_a_clusters_end_carries_it(db_session, member, project, fleet) -> None:  # noqa: F811
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    rows = {job.cluster_number: job.instances[-1] for job in cluster.members}
    clusters.end(db_session, cluster, ComputeClusterState.SUCCEEDED, "Finished.", now=site.now)
    for number, files in ((1, dict(saved_files.ALL_SAVED)), (2, saved_files.lost([{"area": "outputs"}]))):
        runner_api.report_exit(db_session, rows[number], 0, now=site.now, files=files)
    site.run(1)
    assert _notice(db_session)["unsaved"] == "On machine 2, some output files weren't saved."
