"""What a batch job's machine does before its command runs, in words for the job's team. A machine that fetches a
large image, or that can't reach storage at once, prepares for minutes, and until its command prints something nothing
else says so."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from krater.compute import clusters
from krater.models import ComputeClusterState, ComputeInstance, ComputeInstanceState, ComputeJob, ComputeJobKind
from krater.models.compute_job import ACTIVE_JOB_STATES

IMAGE = "The machine gets the job's image and starts. The first time a machine gets a large image takes minutes."
FILES = "The machine is up. It fetches the job's checkpoints and input files, then the command starts."
THEN = "Then the command starts."
#: What the runner calls its phase while it fetches them (`whileRestoring` in runner/main.go).
RESTORING = "restoring"
#: Krater's own key in `ComputeInstance.last_heartbeat`: when the runner last said that its command can't run yet.
SEEN_AT = "preparing_at"


def words(session: Session, job: ComputeJob) -> str | None:
    """None when there is nothing to say: no machine, a box, a job that has ended, or a command that may run already."""
    if job.kind is not ComputeJobKind.JOB or job.state not in ACTIVE_JOB_STATES:
        return None
    live = [row for row in job.instances if row.is_live]
    if not live or live[-1].state not in (ComputeInstanceState.PROVISIONING, ComputeInstanceState.RUNNING):
        return None
    instance = live[-1]
    if instance.runner_starts < instance.runner_starts_needed:
        return IMAGE
    if coming := _coming(instance):
        return coming
    if _fetching(instance):
        return FILES
    if job.cluster is not None and job.cluster.state is ComputeClusterState.STARTING:
        ready = clusters.ready(session, job.cluster)
        if job.cluster_number in ready:
            return f"The machine is ready. It waits for the others: {len(ready)} of {job.cluster.machines} are ready."
    return None


def command_since(job: ComputeJob) -> datetime | None:
    """Since when a running batch job's command runs, to within a heartbeat, or None while it can't run yet. Warnings
    about what the command does or doesn't do count from here.

    The runner doesn't report the start. A job on one machine says `restoring` until then. A cluster's machines say
    `running` before they even wait for each other, so what tells is the round, and the files that they report while
    these arrive. None of their commands counts as running while one of the machines still gets its files: with a model
    they wait for that one, though those that have theirs report no files any more. Runners from before large files
    get everything before they join a round."""
    if job.cluster is None:
        rows = [row for row in job.instances if row.is_live][-1:]
        times = []
    else:
        if job.cluster.state is not ComputeClusterState.RUNNING or job.cluster.round_started_at is None:
            return None
        rows = [clusters.current(member) for member in job.cluster.members]
        times = [job.cluster.round_started_at]
    if not rows:
        return None
    for row in rows:
        if row is None or row.entered_running_at is None or row.runner_starts < row.runner_starts_needed:
            return None
        beat = row.last_heartbeat or {}
        if _fetching(row) or _files(beat) is not None:
            return None
        times.append(row.runner_started_at or row.entered_running_at)
        if beat.get(SEEN_AT):
            seen = datetime.fromisoformat(beat[SEEN_AT])
            if seen == row.last_heartbeat_at:
                return None
            times.append(seen)
    return max(times)


def note(session: Session, instance: ComputeInstance, before: dict | None, *, now: datetime) -> None:
    """Keep, with the heartbeat that `instance` just sent, when it last said that its command can't run yet."""
    beat = instance.last_heartbeat or {}
    if (
        beat.get("phase") == RESTORING
        or _files(beat) is not None
        or (instance.job.cluster is not None and clusters.gets_checkpoint(session, instance))
    ):
        instance.last_heartbeat = {**beat, SEEN_AT: now.isoformat()}
    elif (before or {}).get(SEEN_AT):
        instance.last_heartbeat = {**beat, SEEN_AT: before[SEEN_AT]}


def _files(beat: dict) -> tuple[int, int] | None:
    """How much of its large files a machine has, and of how much, while they arrive."""
    got, total = beat.get("files_bytes"), beat.get("files_total")
    if not isinstance(got, int) or not isinstance(total, int) or not 0 <= got <= total or not total:
        return None
    return got, total


def _coming(instance: ComputeInstance) -> str | None:
    files = _files(instance.last_heartbeat or {})
    if files is None:
        return None
    got, total = files
    text = f"The machine gets the job's model and large inputs: {got / 1e9:.1f} of {total / 1e9:.1f} GB. "
    if instance.job.model is not None and instance.job.model.arriving:
        text += "The rest of the model is still coming from Hugging Face. "
    return text + THEN


def gets_files(instance: ComputeInstance) -> bool:
    """As its last heartbeat says, so its command hasn't begun."""
    beat = instance.last_heartbeat or {}
    return beat.get("phase") == RESTORING or _files(beat) is not None


def _fetching(instance: ComputeInstance) -> bool:
    beat, started = instance.last_heartbeat_at, instance.runner_started_at
    if beat is None or started is None:
        return False
    # The start itself counts as a heartbeat. Until the next one, the last thing it said is of the run before.
    return beat <= started or (instance.last_heartbeat or {}).get("phase") == RESTORING
