"""What a batch job's machine does before its command runs, in words for the job's team. A machine that fetches a
large image, or that can't reach storage at once, prepares for minutes, and until its command prints something nothing
else says so."""

from __future__ import annotations

from sqlalchemy.orm import Session

from krater.compute import clusters
from krater.models import ComputeClusterState, ComputeInstance, ComputeInstanceState, ComputeJob, ComputeJobKind
from krater.models.compute_job import ACTIVE_JOB_STATES

IMAGE = "The machine gets the job's image and starts. The first time a machine gets a large image takes minutes."
FILES = "The machine is up. It fetches the job's checkpoints and input files, then the command starts."
THEN = "Then the command starts."
#: What the runner calls its phase while it fetches them (`whileRestoring` in runner/main.go).
RESTORING = "restoring"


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


def _coming(instance: ComputeInstance) -> str | None:
    beat = instance.last_heartbeat or {}
    got, total = beat.get("files_bytes"), beat.get("files_total")
    if not isinstance(got, int) or not isinstance(total, int) or not 0 <= got <= total or not total:
        return None
    text = f"The machine gets the job's model and large inputs: {got / 1e9:.1f} of {total / 1e9:.1f} GB. "
    if instance.job.model is not None and instance.job.model.arriving:
        text += "The rest of the model is still coming from Hugging Face. "
    return text + THEN


def gets_files(instance: ComputeInstance) -> bool:
    """As its last heartbeat says, so its command hasn't begun."""
    beat = instance.last_heartbeat or {}
    return beat.get("phase") == RESTORING or _coming(instance) is not None


def _fetching(instance: ComputeInstance) -> bool:
    beat, started = instance.last_heartbeat_at, instance.runner_started_at
    if beat is None or started is None:
        return False
    # The start itself counts as a heartbeat. Until the next one, the last thing it said is of the run before.
    return beat <= started or (instance.last_heartbeat or {}).get("phase") == RESTORING
