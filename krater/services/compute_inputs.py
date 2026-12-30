"""A project's inputs: files its team uploads once (on its Inputs page, or `krater inputs upload`) for jobs to use.

They live in the project's storage at `projects/{id}/inputs/<name>` and count toward its storage quota. A job names
the ones it wants (`--input data/train.tar`, or `--input data/` for a folder); its runner copies those into
`$KRATER_INPUT_DIR` before the command starts, and the job fails to start rather than run without them. Their size,
at queue time, counts as data into the machine in the transfer estimate and when choosing a host. The download itself
is billed as it happens, through the runner's network count (`docs/compute/runner.md`).

A finished job's outputs and checkpoints can be inputs too (`--input job:<id>/outputs/`, `krater.compute.job_refs`), and
a job can start from another one's checkpoints (`start_from`). Both only within a project.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import job_refs, runner_api
from krater.models import ComputeJob, ComputeJobKind, Project
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.services import audit, compute_settings, teams
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, ValidationFailed
from krater.storage import ObjectStore

#: The most names one job can ask for.
MAX_NAMES = 50
#: The most jobs that a chain of "starts from its checkpoints" goes back: each is a listing of the storage at a start.
MAX_SOURCES = 20


@dataclass(frozen=True)
class InputFile:
    name: str
    size_bytes: int


def _team_only(actor: Actor, project: Project) -> None:
    if not (actor.is_member and teams.on_team(project, actor.user.id)):
        raise NotAllowed("Only the project's team can change its inputs.")


def list_inputs(store: ObjectStore, project_id: uuid.UUID) -> list[InputFile]:
    prefix = runner_api.inputs_prefix(project_id)
    files = [InputFile(item.key[len(prefix) :], item.size_bytes) for item in store.list_prefix(prefix)]
    return sorted(files, key=lambda f: f.name)


@dataclass(frozen=True)
class Row:
    """A line of the inputs as a page shows them: a file, or a folder with all that is in it. `name` is what a job
    names it by, so a folder's ends in /."""

    name: str
    label: str
    files: int
    size_bytes: int

    @property
    def is_folder(self) -> bool:
        return self.name.endswith("/")


def in_folder(files: list[InputFile], folder: str = "") -> list[Row]:
    """What is directly in `folder` ("" for the top, else its name ending in /): folders first, then files."""
    found: dict[str, Row] = {}
    for file in files:
        if not file.name.startswith(folder):
            continue
        label, sep, _ = file.name[len(folder) :].partition("/")
        row = found.get(label + sep) or Row(folder + label + sep, label + sep, 0, 0)
        found[label + sep] = Row(row.name, row.label, row.files + 1, row.size_bytes + file.size_bytes)
    return sorted(found.values(), key=lambda row: (not row.is_folder, row.label.casefold()))


def check_names(names: list[str] | tuple[str, ...]) -> list[str]:
    """The names a job asks for, checked (each a stored name, or a folder ending in /, or another job's files:
    `job_refs`). Raises `ValidationFailed`."""
    if len(names) > MAX_NAMES:
        raise ValidationFailed({"inputs": f"Ask for at most {MAX_NAMES} inputs; name a folder (ending in /) instead."})
    checked = []
    for name in names:
        try:
            if job_refs.is_ref(name):
                ref = job_refs.parse(name)
                if ref is None:
                    raise ValidationFailed(
                        {
                            "inputs": f"'{name}' names no job's files. Write job:, its id (or the first "
                            f"{job_refs.MIN_ID} characters), and /outputs/ or /checkpoints/."
                        }
                    )
                name = str(ref)
                if ref.name:
                    runner_api.check_name(ref.name.removesuffix("/"))
            else:
                runner_api.check_name(name.removesuffix("/"))
        except ValidationFailed as exc:
            if "inputs" in exc.errors:
                raise
            raise ValidationFailed({"inputs": f"'{name}' isn't a usable input name."}) from None
        if name not in checked:
            checked.append(name)
    return checked


def resolve(store: ObjectStore, project_id: uuid.UUID, names: list[str] | tuple[str, ...]) -> int:
    """The total size of the stored inputs `names` picks. Raises `ValidationFailed` for a name that matches nothing,
    so a typo fails at submit and not on a rented machine."""
    names = check_names(names)
    if not names:
        return 0
    files, missing = runner_api.asked_for(store, project_id, names)
    if own := [name for name in missing if not job_refs.is_ref(name)]:
        raise ValidationFailed({"inputs": f"No input named {', '.join(own)}. The project's Inputs page lists them."})
    if missing:
        raise ValidationFailed(
            {"inputs": f"Nothing is stored at {', '.join(missing)}. The job's page lists its files."}
        )
    return sum(item.size_bytes for item in files.values())


def _finished(session: Session, project: Project, typed: str, field: str) -> ComputeJob:
    """The finished job of `project` with the id `typed`, or whose id starts with it. Raises `ValidationFailed`."""
    typed = typed.strip().lower()
    found: list[ComputeJob] = []
    if len(typed) >= job_refs.MIN_ID and set(typed) <= set("0123456789abcdef-"):
        found = list(
            session.scalars(
                sa.select(ComputeJob)
                .where(ComputeJob.project_id == project.id, sa.cast(ComputeJob.id, sa.String).startswith(typed))
                .limit(2)
            )
        )
    if not found:
        raise ValidationFailed({field: f"The project has no job {typed}. Give its id, as on its page."})
    if len(found) > 1:
        raise ValidationFailed({field: f"Several jobs of the project start with {typed}. Give the whole id."})
    job = found[0]
    if job.state not in FINISHED_JOB_STATES or (job.cluster is not None and job.cluster.saving):
        # It may still replace its files, and its outputs are stored only when it ends.
        raise ValidationFailed({field: f"Job {job.id} hasn't finished. Queue this one when it has."})
    return job


def resolve_jobs(session: Session, project: Project, names: tuple[str, ...]) -> tuple[str, ...]:
    """`names` with the whole id of each job whose files they name. Raises `ValidationFailed` for one that isn't a
    finished job of the project."""
    full = []
    for name in names:
        if (ref := job_refs.parse(name)) is not None:
            name = str(job_refs.JobRef(str(_finished(session, project, ref.job, "inputs").id), ref.area, ref.name))
        if name not in full:
            full.append(name)
    return tuple(full)


def start_from(session: Session, store: ObjectStore, project: Project, typed: str) -> tuple[tuple[str, ...], int]:
    """The jobs whose checkpoints a new job starts from when it names `typed`, nearest first, and their size. Raises
    `ValidationFailed`."""

    def refuse(why: str) -> ValidationFailed:
        return ValidationFailed({"checkpoints_from": why})

    job = _finished(session, project, typed, "checkpoints_from")
    if job.kind is ComputeJobKind.BOX:
        raise refuse("A box has no checkpoints. Start a box that continues its workspace instead.")
    if job.cluster_id is not None:
        raise refuse(
            "The checkpoints of a job on several machines are in parts. Name them as an input instead: "
            f"job:{job.id}/checkpoints/."
        )
    sources = (str(job.id), *(job.checkpoint_sources or ()))
    if len(sources) > MAX_SOURCES:
        raise refuse(
            f"That job goes back over {MAX_SOURCES - 1} others already, the most there can be. Start from an earlier "
            "one, or have a job write a whole checkpoint to its outputs, and name that as an input."
        )
    files = runner_api.source_checkpoints(store, project.id, list(sources))
    if not files:
        raise refuse(f"Job {job.id} stored no checkpoints.")
    return sources, sum(item.size_bytes for item in files.values())


def begin_upload(
    session: Session, store: ObjectStore, actor: Actor, *, project: Project, name: str, size: int, now: datetime
) -> dict[str, Any]:
    """Presigned URL(s) for uploading input `name` of `size` bytes, within the project's storage quota (as a machine's
    uploads are, and with the SIFs built from its definition files). Commits (`runner_api.reserve_upload`)."""
    _team_only(actor, project)
    key = runner_api.inputs_prefix(project.id) + runner_api.check_name(name)
    quota = compute_settings.effective_policy(session, project).storage_quota_gb * 1024**3
    return runner_api.reserve_upload(
        session, store, project.id, key, name, size, quota_bytes=quota, now=now, with_built=True
    )


def begin_uploads(
    session: Session, store: ObjectStore, actor: Actor, *, project: Project, files: Any, now: datetime
) -> list[dict[str, Any]]:
    """`begin_upload` for up to `runner_api.MAX_BATCH_UPLOADS` files (`[{"name", "size"}]`) in one call: the browser
    sends a folder of thousands of files, and its requests are limited to 120 a minute. A file that can't be uploaded
    gets an `error` in its place (`runner_api.begin_uploads`). Commits."""
    _team_only(actor, project)
    prefix = runner_api.inputs_prefix(project.id)
    return runner_api.reserve_uploads(
        session,
        store,
        project.id,
        files,
        key=lambda name: prefix + runner_api.check_name(name),
        quota_bytes=compute_settings.effective_policy(session, project).storage_quota_gb * 1024**3,
        now=now,
        with_built=True,
    )


def complete_upload(
    store: ObjectStore, actor: Actor, *, project: Project, name: str, upload_id: str, etags: list[str]
) -> None:
    _team_only(actor, project)
    key = runner_api.inputs_prefix(project.id) + runner_api.check_name(name)
    runner_api.finish_upload(store, key, upload_id, etags)


#: The starter job (`examples/starter`, also what `krater init` writes): its script, put in a project's inputs
#: under `STARTER_INPUT` for the web form's "Try the starter job", since the web form takes an image, not a folder.
STARTER_SCRIPT = Path(__file__).resolve().parents[2] / "examples" / "starter" / "train.py"
STARTER_INPUT = "starter/"


def ensure_starter(store: ObjectStore, actor: Actor, *, project: Project) -> str:
    """Put the starter's train.py in the project's inputs (again if it changed). Returns the input folder name."""
    _team_only(actor, project)
    content = STARTER_SCRIPT.read_bytes()
    key = runner_api.inputs_prefix(project.id) + STARTER_INPUT + "train.py"
    if store.read_prefix(key, len(content) + 1) != content:
        store.put_bytes(key, content, content_type="text/x-python")
    return STARTER_INPUT


#: An admin's delete of a team's inputs (`delete_input`).
AUDIT_INPUT_DELETED = "compute_input_deleted"


def can_delete(actor: Actor, project: Project) -> bool:
    """Its team, and admins: they may delete any project's files (the rest of the inputs stays the team's)."""
    return actor.is_admin or (actor.is_member and teams.on_team(project, actor.user.id))


def delete_input(session: Session, store: ObjectStore, actor: Actor, *, project: Project, name: str) -> int:
    """Delete input `name`, or everything under it when it ends in /. Returns how many files went. Jobs already
    queued that asked for it fail to start. An admin off the team writes an `AuditEvent`; the caller commits."""
    if not can_delete(actor, project):
        raise NotAllowed("Only the project's team and admins can delete its inputs.")
    prefix = runner_api.inputs_prefix(project.id)
    stored = [f.name for f in list_inputs(store, project.id)]
    gone = runner_api.selected(stored, [name])
    if not gone:
        raise ValidationFailed({"name": f"No input named {name}."})
    for each in gone:
        store.delete(prefix + each)
    runner_api.forget_stored(store, project.id, [prefix + each for each in gone])
    if not teams.on_team(project, actor.user.id):
        audit.record(
            session,
            actor,
            AUDIT_INPUT_DELETED,
            project=project,
            payload={"name": name, "objects": len(gone), "paths": gone[:100]},
        )
    return len(gone)
