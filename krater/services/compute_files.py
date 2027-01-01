"""What a job left in Krater's storage, for its team: its output log, outputs and checkpoints.

The runner uploads them through presigned URLs (`krater.compute.runner_api`), under
`projects/<project>/jobs/<job>/<area>/`: the command's output to `logs/attempt-<n>.log` every minute and when it
exits, `$KRATER_OUTPUT_DIR` to `outputs/` when it exits, `$KRATER_CHECKPOINT_DIR` to `checkpoints/` every 10 minutes
and when it exits. This module lists them, shows the end of a log, and hands out short-lived download URLs. Its team
can also delete them (`delete_files`), once the job has finished and no job still to run uses them, to free the
project's storage.

Only the project's team and admins may read them: outputs and logs can hold anything the job printed or wrote.
Framework-free; the job page, the API and the `krater` CLI call it.
"""

from __future__ import annotations

import bisect
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import job_refs, stored_usage
from krater.models import AuditEvent, ComputeCluster, ComputeJob, Project
from krater.models.compute_cluster import FINAL_CLUSTER_STATES
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.services import audit, teams
from krater.services.actor import Actor
from krater.services.compute_jobs import MAX_REASON
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.storage import ObjectStore

#: The areas a member can read here. A box's workspace is read through `krater.services.workspaces`.
AREAS = ("outputs", "checkpoints", "logs")
#: How much of the end of a log the job page and `krater logs` show by default.
LOG_TAIL_BYTES = 64 * 1024
#: A download URL works this long: long enough to start a big download, short enough not to matter if it leaks.
DOWNLOAD_EXPIRES_SECONDS = 15 * 60
_LOG_NAME = re.compile(r"^attempt-(\d+)\.log$")


@dataclass(frozen=True)
class JobFile:
    area: str
    name: str
    size_bytes: int
    modified: datetime | None = None


@dataclass(frozen=True)
class LogTail:
    attempt: int
    text: str
    size_bytes: int
    truncated: bool  # the log is longer than what's in `text`


def can_read(actor: Actor, project: Project) -> bool:
    is_team = teams.on_team(project, actor.user.id)
    return is_team or actor.is_admin


def require_read(actor: Actor, project: Project) -> None:
    if not can_read(actor, project):
        raise NotAllowed("Only the project's team and admins can read a job's output and files.")


def prefix(job: ComputeJob, area: str) -> str:
    return f"projects/{job.project_id}/jobs/{job.id}/{area}/"


def list_files(store: ObjectStore, actor: Actor, *, job: ComputeJob) -> list[JobFile]:
    """Every file the job left, by area (outputs, checkpoints, logs) and name."""
    require_read(actor, job.project)
    files = []
    for area in AREAS:
        start = prefix(job, area)
        files += [
            JobFile(area, item.key[len(start) :], item.size_bytes, item.last_modified)
            for item in store.list_prefix(start)
        ]
    return sorted(files, key=lambda f: (AREAS.index(f.area), f.name))


def download_url(store: ObjectStore, actor: Actor, *, job: ComputeJob, area: str, name: str) -> str:
    """A short-lived URL for one of the job's files. Only for a file that exists, so a name can't reach elsewhere."""
    require_read(actor, job.project)
    found = next((f for f in list_files(store, actor, job=job) if f.area == area and f.name == name), None)
    if area not in AREAS or found is None:
        raise NotFound("No such file.")
    # The key comes from the listing, not the request: the URL can only point at a file the job really has.
    return store.presign_download(prefix(job, found.area) + found.name, expires=DOWNLOAD_EXPIRES_SECONDS)


def list_downloads(store: ObjectStore, actor: Actor, *, job: ComputeJob) -> list[tuple[JobFile, str]]:
    """Every file the job left with a short-lived download URL, from one listing (`krater download`)."""
    return [
        (f, store.presign_download(prefix(job, f.area) + f.name, expires=DOWNLOAD_EXPIRES_SECONDS))
        for f in list_files(store, actor, job=job)
    ]


def log_attempts(files: list[JobFile]) -> list[int]:
    """The attempts that have an output log, oldest first."""
    return sorted(int(match[1]) for f in files if f.area == "logs" and (match := _LOG_NAME.match(f.name)))


def log_tail(
    store: ObjectStore, actor: Actor, *, job: ComputeJob, attempt: int | None = None, max_bytes: int = LOG_TAIL_BYTES
) -> LogTail | None:
    """The end of the job's output log: `attempt`'s, or the latest attempt that has one. `None` if there's none yet."""
    require_read(actor, job.project)
    return _tail(store, prefix(job, "logs"), attempt, max_bytes)


def log_tails(store: ObjectStore, actor: Actor, jobs: list[ComputeJob], *, max_bytes: int) -> list[LogTail | None]:
    """`log_tail` of each of `jobs`, several at once: a job can have many machines."""
    for job in jobs:
        require_read(actor, job.project)
    where = [prefix(job, "logs") for job in jobs]  # here, since the threads must not use the database session
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(lambda each: _tail(store, each, None, max_bytes), where))


def _tail(store: ObjectStore, where: str, attempt: int | None, max_bytes: int) -> LogTail | None:
    logs = {}
    for item in store.list_prefix(where):
        match = _LOG_NAME.match(item.key.rsplit("/", 1)[-1])
        if match:
            logs[int(match[1])] = item
    if not logs:
        return None
    chosen = attempt if attempt is not None else max(logs)
    item = logs.get(chosen)
    if item is None:
        return None
    raw = store.read_tail(item.key, max_bytes) or b""
    truncated = item.size_bytes > len(raw)
    text = raw.decode("utf-8", errors="replace")
    if truncated and "\n" in text:
        text = text.split("\n", 1)[1]  # start at a whole line
    return LogTail(attempt=chosen, text=text, size_bytes=item.size_bytes, truncated=truncated)


#: A checkpoint is overdue once nothing new has been stored for this many upload intervals...
OVERDUE_INTERVALS = 2
#: ...and, before the first one, this much longer: the command has to start and write it first.
FIRST_CHECKPOINT_GRACE_SECONDS = 300


def checkpoint_freshness(
    files: list[JobFile],
    *,
    every_minutes: int,
    running_since: datetime | None,
    now: datetime,
    gap_minutes: float | None = None,
) -> dict:
    """When a checkpoint last reached storage, and whether that's overdue: nothing stored for `OVERDUE_INTERVALS`
    upload intervals since the newest checkpoint, or since the machine started running (`running_since`) when that's
    later, as after a move (checkpoints restored from an earlier machine keep their old times). `gap_minutes`: the
    job's own usual gap between saves (`krater.compute.save_rhythm`), waited for on top, since a program that saves
    less often than the runner uploads stores nothing new in between."""
    times = [f.modified for f in files if f.area == "checkpoints" and f.modified is not None]
    newest = max(times) if times else None
    since = max((t for t in (newest, running_since) if t is not None), default=None)
    grace = (
        0
        if newest is not None and (running_since is None or newest >= running_since)
        else (FIRST_CHECKPOINT_GRACE_SECONDS)
    )
    allowed = (OVERDUE_INTERVALS * every_minutes + (gap_minutes or 0)) * 60 + grace
    overdue = since is not None and (now - since).total_seconds() > allowed
    minutes = int((now - newest).total_seconds() // 60) if newest else None
    gap = round(gap_minutes) if gap_minutes else None
    return {"newest": newest, "minutes_ago": minutes, "overdue": overdue, "gap_minutes": gap}


# -- Deleting them ---------------------------------------------------------------------------------------------------

AUDIT_JOB_FILES_DELETED = "compute_job_files_deleted"


def can_delete(actor: Actor, project: Project) -> bool:
    """Its team while the project goes on, and admins always. Once it has finished, its files are deleted on its date
    anyway, and the result archive copies what is there then (docs/compute/result-archive.md); an admin may still
    delete them, with a reason (`delete_files`)."""
    return actor.is_admin or (can_read(actor, project) and project.finished_at is None)


def finished_note(project: Project) -> str | None:
    """Why the team can't delete a finished project's files, or None while it goes on."""
    if project.finished_at is None:
        return None
    on = project.files_delete_on
    until = f" until Krater deletes them on {on:%B} {on.day}, {on.year}" if on else ""
    return f"The project has finished, so its files stay as they are{until}."


def not_yet(job: ComputeJob) -> str | None:
    """Why the job's files can't be deleted now, whoever asks; None when they can."""
    if job.state not in FINISHED_JOB_STATES or (job.cluster is not None and job.cluster.saving):
        # A running job uploads them again, and one that stopped needs them to go on.
        return "The job hasn't finished. Delete its files once it has."
    if job.cluster is not None and not job.cluster.is_final:
        return "The job is still running on its other machines. Delete this machine's files once it has finished."
    if any(row.is_live for row in job.instances):
        # A finished job's machine may still upload its last outputs, checkpoints and logs until Krater gives it back
        # (`runner_api._writable` stops only a box's workspace): a file deleted now could come back.
        return "Its machine hasn't been given back yet, and may still store its last files. Try again in a few minutes."
    return None


def _unfinished(session: Session, project_id) -> list[ComputeJob]:
    """The project's jobs that may still read files: not finished, or a machine of a cluster that isn't over."""
    return list(
        session.scalars(
            sa.select(ComputeJob)
            .outerjoin(ComputeCluster, ComputeJob.cluster_id == ComputeCluster.id)
            .where(
                ComputeJob.project_id == project_id,
                sa.or_(
                    ComputeJob.state.not_in(FINISHED_JOB_STATES),
                    sa.and_(ComputeJob.cluster_id.is_not(None), ComputeCluster.state.not_in(FINAL_CLUSTER_STATES)),
                ),
            )
            .order_by(ComputeJob.created_at)
        )
    )


def _one_each(jobs: list[ComputeJob]) -> list[ComputeJob]:
    """One row for each job as people see it: every machine of a cluster has a row of its own."""
    seen, kept = set(), []
    for job in jobs:
        if (whole := job.cluster_id or job.id) not in seen:
            seen.add(whole)
            kept.append(job)
    return kept


@dataclass(frozen=True)
class _Reader:
    """A job still to finish that reads some of another job's files, with what of them, parsed once."""

    job: ComputeJob
    starts_from: bool  # all of its checkpoints, as `--checkpoints-from`
    refs: tuple[job_refs.JobRef, ...]  # its inputs that name the other job's files

    def reads_area(self, area: str) -> bool:
        return (area == "checkpoints" and self.starts_from) or any(ref.area == area for ref in self.refs)

    def reads(self, area: str, name: str) -> bool:
        return (area == "checkpoints" and self.starts_from) or any(
            ref.area == area and ref.picks(name) for ref in self.refs
        )


def _readers(session: Session, job: ComputeJob) -> list[_Reader]:
    """The project's jobs still to finish that read some of `job`'s files. A job queued with them names them by its
    whole id (`compute_inputs.resolve_jobs`)."""
    found = []
    for other in _unfinished(session, job.project_id):
        if other.id == job.id:
            continue
        starts_from = str(job.id) in (other.checkpoint_sources or ())
        refs = tuple(
            ref
            for name in other.input_names or ()
            if (ref := job_refs.parse(name)) is not None and ref.job == str(job.id)
        )
        if starts_from or refs:
            found.append(_Reader(other, starts_from, refs))
    return found


def in_use(session: Session, job: ComputeJob) -> dict[str, list[ComputeJob]]:
    """For each kind of `job`'s files, the jobs still to finish that read some of it, once each."""
    found = _readers(session, job)
    return {area: _one_each([r.job for r in found if r.reads_area(area)]) for area in AREAS}


def readers(session: Session, job: ComputeJob, files: list[JobFile]) -> dict[tuple[str, str], list[ComputeJob]]:
    """For each of `files` that a job still to finish reads, those jobs (once each): what can't be deleted now."""
    found = _readers(session, job)
    if not found:
        return {}
    read = {}
    for f in files:
        if users := _one_each([r.job for r in found if r.reads(f.area, f.name)]):
            read[(f.area, f.name)] = users
    return read


def started_from(session: Session, job: ComputeJob) -> list[ComputeJob]:
    """The finished jobs that started from `job`'s checkpoints. Each stored only what it changed, so a job that starts
    from one of them later gets the rest from `job`: without its checkpoints, it gets only that part."""
    return _one_each(
        list(
            session.scalars(
                sa.select(ComputeJob)
                .where(
                    ComputeJob.project_id == job.project_id,
                    ComputeJob.id != job.id,
                    ComputeJob.checkpoint_sources.is_not(None),
                    ComputeJob.checkpoint_sources.contains([str(job.id)]),
                )
                .order_by(ComputeJob.created_at)
            )
        )
    )


def check_areas(areas: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """The areas asked for, in `AREAS`' order; all of them for None. An empty list is refused: it chose nothing."""
    if areas is None:
        return AREAS
    if not areas:
        raise ValidationFailed({"areas": "Choose which kinds of files to delete."})
    unknown = [area for area in areas if area not in AREAS]
    if unknown:
        raise ValidationFailed(
            {"areas": f"No such kind of file: {', '.join(unknown)}. Choose from {', '.join(AREAS)}."}
        )
    return tuple(area for area in AREAS if area in areas)


#: The most paths one delete names: a page posts what is ticked in one folder, `krater delete-files` what it matched.
MAX_PATHS = 10_000


def path_of(f: JobFile) -> str:
    """How a page and `krater delete-files` name a file: its area, then its name (`checkpoints/step-100/model.pt`)."""
    return f"{f.area}/{f.name}"


def pick(files: list[JobFile], paths: list[str] | tuple[str, ...]) -> list[JobFile]:
    """The files that `paths` name: a file's path, a folder's ending in "/" (`checkpoints/step-100/`), or a whole area
    (`logs/`). Raises `ValidationFailed` for a path that names nothing, so a typo deletes nothing."""
    if not paths:
        raise ValidationFailed({"paths": "Choose the files to delete."})
    if len(paths) > MAX_PATHS:
        raise ValidationFailed({"paths": f"Choose at most {MAX_PATHS:,} at once."})
    by_path = {path_of(f): f for f in files}
    ordered = sorted(by_path)  # a folder's files are side by side, from where its path would be
    chosen: dict[str, JobFile] = {}
    missing = []
    for path in paths:
        if not isinstance(path, str) or not path:
            raise ValidationFailed({"paths": "Name each file as a string, such as outputs/model.bin."})
        if path.endswith("/"):
            start = end = bisect.bisect_left(ordered, path)
            while end < len(ordered) and ordered[end].startswith(path):
                end += 1
            hits = ordered[start:end]
        else:
            hits = [path] if path in by_path else []
        if not hits:
            missing.append(path)
        chosen.update((hit, by_path[hit]) for hit in hits)
    if missing:
        shown = ", ".join(missing[:5]) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
        raise ValidationFailed({"paths": f"The job has nothing stored at {shown}."})
    return sorted(chosen.values(), key=lambda f: (AREAS.index(f.area), f.name))


@dataclass(frozen=True)
class Deleted:
    files: int
    bytes: int


@dataclass(frozen=True)
class Deletion:
    """What the team deleted of the job, from the audit log: what its page says instead of "it left none"."""

    whole: tuple[str, ...]  # the kinds deleted entirely, in `AREAS`' order
    some: bool  # and some files of other kinds
    last_at: datetime


def deletion(session: Session, job: ComputeJob) -> Deletion | None:
    """What of the job's files was deleted (`delete_files`), and when last; None if nothing was."""
    rows = session.execute(
        sa.select(AuditEvent.payload, AuditEvent.created_at).where(
            AuditEvent.project_id == job.project_id,
            AuditEvent.action == AUDIT_JOB_FILES_DELETED,
            AuditEvent.payload["job_id"].astext == str(job.id),
        )
    ).all()
    if not rows:
        return None
    whole = {area for payload, _ in rows for area in payload.get("whole_areas", ())}
    some = any(set(payload.get("areas", ())) - whole for payload, _ in rows)
    return Deletion(tuple(area for area in AREAS if area in whole), some, max(at for _, at in rows))


def delete_files(
    session: Session,
    store: ObjectStore,
    actor: Actor,
    *,
    job: ComputeJob,
    areas: list[str] | tuple[str, ...] | None = None,
    paths: list[str] | tuple[str, ...] | None = None,
    reason: str | None = None,
    now: datetime,
) -> Deleted:
    """Delete some of the job's stored files: those `paths` names (`pick`), else all of `areas` (all of outputs,
    checkpoints and logs when neither is given). By its team or an admin, once it has finished and while its project
    goes on. Refused, and nothing deleted, while a job still to finish reads any of them. They are gone for good:
    Krater keeps no other copy. Writes an `AuditEvent`; the caller commits.

    An admin who gives a `reason` deletes them whatever those rules say (admins are all powerful): from a job still
    running, which may store them again or lose its progress, from a finished project, and while other jobs read them,
    which then fail. The event records the reason and the rules it overrode."""
    project = job.project
    if not can_read(actor, project):
        raise NotAllowed("Only the project's team and admins can delete a job's files.")
    reason = (reason or "").strip() or None
    if reason is not None and not actor.is_admin:
        raise NotAllowed("Only Krater's admins can delete files that the rules keep.")
    if reason is not None and len(reason) > MAX_REASON:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_REASON:,} characters."})
    overrode: list[str] = []

    def refuse(rule: str, message: str) -> None:
        if reason is not None:
            overrode.append(rule)
            return
        if actor.is_admin:
            message += " As an admin you can delete them anyway: give a reason (krater: --reason)."
        raise InvalidState(message)

    if (note := finished_note(project)) is not None:
        refuse("project_finished", note)
    if paths is not None and areas is not None:
        raise ValidationFailed({"paths": "Name either files or kinds of files, not both."})
    kinds = check_areas(areas) if paths is None else AREAS
    # As `workspaces.delete` does. A job queued from now on finds the files gone at submit (`compute_inputs.resolve`);
    # one whose submit read them just before fails when it starts, as with a deleted input.
    session.refresh(job, with_for_update=True)
    if (why := not_yet(job)) is not None:
        refuse("not_finished", why)
    # The keys come from the listing, never from the request: a path can only reach a file this job has.
    stored = [f for f in list_files(store, actor, job=job) if f.area in kinds]
    chosen = pick(stored, paths) if paths is not None else stored
    if not chosen:  # nothing of those kinds is stored: nothing to delete, or to put on the record
        return Deleted(0, 0)
    if read := readers(session, job, chosen):
        users = _one_each([other for jobs in read.values() for other in jobs])
        named = ", ".join(f"{other.whole.name} ({other.whole.state.value})" for other in users[:3])
        more = f" and {len(users) - 3} more" if len(users) > 3 else ""
        files = ", ".join(f"{area}/{name}" for area, name in list(read)[:3]) + (" ..." if len(read) > 3 else "")
        refuse(
            "read_by_jobs",
            f"Jobs still to finish read some of these files ({files}): {named}{more}. Delete them once those have "
            "ended, or leave those files out.",
        )
        reading = [str(other.id) for other in users]
    else:
        reading = []
    keys = [prefix(job, f.area) + f.name for f in chosen]
    for key in keys:
        store.delete(key)
    stored_usage.forget_stored(store, project.id, keys)
    gone = Deleted(len(chosen), sum(f.size_bytes for f in chosen))
    touched = [area for area in AREAS if any(f.area == area for f in chosen)]
    gone_paths = {path_of(f) for f in chosen}
    left = {f.area for f in stored if path_of(f) not in gone_paths}
    audit.record(
        session,
        actor,
        AUDIT_JOB_FILES_DELETED,
        project=project,
        payload={
            "job_id": str(job.id),
            "name": job.whole.name,
            "areas": touched,
            # Kinds of which nothing is left: the job page says these were deleted.
            "whole_areas": [area for area in touched if area not in left],
            # The first ones, for whoever reads the log: a folder can hold thousands.
            "paths": [path_of(f) for f in chosen[:100]],
            "objects": gone.files,
            "bytes": gone.bytes,
            "at": now.isoformat(),
            # An admin's override: the rules it set aside, and the jobs that read what went.
            **({"overrode": overrode, "read_by": reading} if overrode else {}),
        },
        reason=reason,
    )
    session.flush()
    return gone
