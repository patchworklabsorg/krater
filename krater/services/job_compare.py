"""Jobs side by side (`krater compare`): what each cost, how long it ran, and the metrics it wrote to
`$KRATER_OUTPUT_DIR/metrics.json`, a JSON object."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, selectinload

from krater.compute import job_refs
from krater.models import ComputeJob, ComputeJobKind, ComputeJobState, Project
from krater.models.compute_job import one_row_each
from krater.services import compute_files
from krater.services.actor import Actor
from krater.services.errors import ValidationFailed
from krater.storage import ObjectStore, StorageError

#: The most jobs in one table: a whole sweep.
MAX_JOBS = 100
#: The biggest metrics.json that Krater reads, and the most rows and characters of it that the table shows.
MAX_BYTES = 256 * 1024
MAX_ROWS = 500
MAX_CELL = 40
_OF_SWEEP = re.compile(r"(.+)-(\d+)\Z", re.DOTALL)


@dataclass(frozen=True)
class Column:
    job: ComputeJob
    metrics: dict[str, Any] = field(default_factory=dict)
    # Why there are no metrics, for the member.
    problem: str | None = None

    @property
    def name(self) -> str:
        return self.job.whole.name


def sweeps_of(jobs: list[ComputeJob]) -> dict[str, list[ComputeJob]]:
    """The jobs that were queued together, by the name before `-0`, `-1`...: each with at least two, in order."""
    found: dict[str, list[tuple[int, ComputeJob]]] = {}
    for job in jobs:
        if job.kind is ComputeJobKind.JOB and (match := _OF_SWEEP.match(job.whole.name)):
            found.setdefault(match[1], []).append((int(match[2]), job))
    return {
        name: [job for _, job in sorted(rows, key=lambda row: (row[0], row[1].queued_at))]
        for name, rows in found.items()
        if len(rows) > 1
    }


def find(session: Session, actor: Actor, typed: str) -> ComputeJob:
    """The job that `typed` names by its id, or the start of it, in any project whose files `actor` may read. Raises
    `ValidationFailed`."""
    ref = typed.strip().lower()
    found: list[ComputeJob] = []
    if len(ref) >= job_refs.MIN_ID and set(ref) <= set("0123456789abcdef-"):
        rows = session.scalars(sa.select(ComputeJob).where(sa.cast(ComputeJob.id, sa.String).startswith(ref)).limit(20))
        found = [job for job in rows if compute_files.can_read(actor, job.project)]
    if len(found) != 1:
        why = "Several jobs start with" if found else "You have no job"
        raise ValidationFailed({"other": f"{why} {typed.strip()[:40]}. Give its whole id, as in its page's address."})
    return found[0]


def comparable(session: Session, project: Project) -> list[ComputeJob]:
    """The project's jobs, newest first. A box has no metrics."""
    return list(
        session.scalars(
            sa.select(ComputeJob)
            .where(ComputeJob.project_id == project.id, ComputeJob.kind == ComputeJobKind.JOB, one_row_each())
            .options(selectinload(ComputeJob.instances))
            .order_by(ComputeJob.created_at.desc(), ComputeJob.queued_at.desc())
        )
    )


def compare(store: ObjectStore, actor: Actor, jobs: list[ComputeJob]) -> list[Column]:
    """Each job with its metrics. The actor must be able to read each job's files."""
    for job in jobs:
        compute_files.require_read(actor, job.project)
    keys = [compute_files.prefix(job, "outputs") + "metrics.json" for job in jobs]
    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(lambda key: _read(store, key), keys))
    return [Column(job, metrics, problem) for job, (metrics, problem) in zip(jobs, answers, strict=True)]


def _read(store: ObjectStore, key: str) -> tuple[dict[str, Any], str | None]:
    try:
        raw = store.read_prefix(key, MAX_BYTES + 1)
    except StorageError:
        return {}, "Krater's storage didn't answer."
    if raw is None:
        return {}, "It has no outputs/metrics.json."
    if len(raw) > MAX_BYTES:
        return {}, f"Its metrics.json is over {MAX_BYTES // 1024} KB."
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}, "Its metrics.json isn't a JSON object."
        return {_shown(name): value for name, value in _flat(data).items()}, None
    except (ValueError, RecursionError):
        return {}, "Its metrics.json isn't valid JSON."


def _flat(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Nested objects as dotted names (`eval.loss`); lists stay as they are."""
    flat: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update(_flat(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.6g}"
    text = _shown(value) if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= MAX_CELL else text[: MAX_CELL - 1] + "…"


def _shown(text: str) -> str:
    """JSON can hold half of a surrogate pair, from a text cut inside an emoji. No page can."""
    return text.encode("utf-8", "replace").decode()


def started_at(job: ComputeJob) -> datetime | None:
    """When the job first ran. `job.started_at` is when the scheduler next looked: minutes after its runner started, or
    never for a job whose command ended before that. A job on several machines starts once all of them are ready."""
    if job.cluster is not None:
        return job.cluster.started_at
    runners = [row.runner_started_at for row in job.instances if row.runner_started_at is not None]
    if job.started_at is None:
        # A smoke test that was stopped at its end succeeded without an exit code.
        ran = job.exit_code is not None or job.state is ComputeJobState.SUCCEEDED
        return runners[-1] if runners and ran else None
    return min([job.started_at, *runners])


def runtime(job: ComputeJob, *, now: datetime) -> str:
    if (started := started_at(job)) is None:
        return "-"
    minutes = max(0, int(((job.ended_at or now) - started).total_seconds() // 60))
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def gpu(job: ComputeJob) -> str:
    """The model it last ran on, else the ones it asks for."""
    if job.instances:
        return job.instances[-1].gpu_name or "-"
    return " or ".join(job.gpu_names or []) or "-"


__all__ = ["Column", "cell", "comparable", "compare", "find", "gpu", "runtime", "started_at", "sweeps_of"]
