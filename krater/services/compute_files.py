"""What a job left in Krater's storage, for its team: its output log, outputs and checkpoints.

The runner uploads them through presigned URLs (`krater.compute.runner_api`), under
`projects/<project>/jobs/<job>/<area>/`: the command's output to `logs/attempt-<n>.log` every minute and when it
exits, `$KRATER_OUTPUT_DIR` to `outputs/` when it exits, `$KRATER_CHECKPOINT_DIR` to `checkpoints/` every 10 minutes
and when it exits. This module lists them, shows the end of a log, and hands out short-lived download URLs.

Only the project's team and admins may read them: outputs and logs can hold anything the job printed or wrote.
Framework-free; the job page, the API and the `krater` CLI call it.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from krater.models import ComputeJob, Project
from krater.services import teams
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, NotFound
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
