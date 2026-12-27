"""Whether an ended job's last files reached Krater's storage, and how Krater says so when they didn't.

A command can end well and its files be lost all the same: the runner saves the last checkpoints, the outputs and the
end of the log after the command, and gives up at some point when storage can't be reached. The job's own result stays
what it was, and `ComputeJob.saved_files` says the rest, written once when the job ends:

- `{"state": "saved"}`: the runner said that everything is stored.
- `{"state": "lost", "areas": [{"area", "files", "bytes"}]}`: it said what isn't. `files` and `bytes` can be missing.
- `{"state": "unknown", "why": ...}`: nobody said. The machine went silent or was stopped at a limit (`SILENT`), or a
  runner from before this report left no log (`NO_LOG`) or only the beginning of one (`LOG_CUT`).
- null: Krater claims nothing. Every job from before this column, one that was cancelled, one whose command never ran,
  and one whose older runner left a whole log with no word of a loss.

What the runner says is a claim by a machine that runs the team's own code: only the kinds that Krater knows and
plausible numbers are kept, and no names. Framework-free.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any

from krater.compute.storage_wait import within
from krater.models import ComputeInstance, ComputeJob, ComputeJobKind, ComputeJobState
from krater.sizes import format_size
from krater.storage import ObjectStore, StorageError

SAVED, LOST, UNKNOWN = "saved", "lost", "unknown"
SILENT, NO_LOG, LOG_CUT = "silent", "no_log", "log_cut"
AREAS = ("checkpoints", "outputs", "logs")
_MOST = 10**15  # of files or bytes: more is nonsense

ALL_SAVED: dict[str, Any] = {"state": SAVED}

#: How long the look at an older runner's log may take while the runner waits for its answer.
LOG_CHECK_SECONDS = 5.0
#: The runner's last lines come after everything the command printed, with some for each failed try before them.
LOG_CHECK_BYTES = 256 * 1024
_WARNED = re.compile(r"krater-runner: WARNING: the ([a-z]+)(?: and ([a-z]+))? were NOT fully saved")
_ENDED = re.compile(r"krater-runner: (the command exited with code|the command stopped \(code|smoke test passed)")
_RESTARTED = "[krater: the runner started again on this machine at "
_FULL = re.compile(r"\[krater: the output passed \d+ MB; the rest isn't saved here\]")


def unknown(why: str) -> dict[str, Any]:
    return {"state": UNKNOWN, "why": why}


def lost(areas: Iterable[dict[str, Any]]) -> dict[str, Any]:
    return {"state": LOST, "areas": list(areas)}


# -- What Krater learns ------------------------------------------------------------------------------------------------


def from_report(unsaved: Any) -> dict[str, Any] | None:
    """What the exit report's `unsaved` says. None without one: the runner is older than it. A malformed one never keeps
    a job from ending; what can be read of it counts."""
    if not isinstance(unsaved, list):
        return None
    areas: dict[str, dict[str, Any]] = {}
    for said in unsaved[:10]:
        if not isinstance(said, dict) or said.get("area") not in AREAS:
            continue
        numbers = {key: said[key] for key in ("files", "bytes") if type(said.get(key)) is int and 0 < said[key] < _MOST}
        areas[said["area"]] = {"area": said["area"], **(numbers if "files" in numbers else {})}
    if areas:
        return lost(areas[area] for area in AREAS if area in areas)
    return dict(ALL_SAVED) if not unsaved else lost([])


def from_log(store: ObjectStore, instance: ComputeInstance) -> dict[str, Any] | None:
    """What an older runner's stored log says at the job's end. The runner writes a line when the command ends and
    uploads the log last, so a log that is missing or has no such line means that the last upload failed, and the ones
    before it may have too. None: nothing is known to be wrong. That includes outputs lost before a log that was cut at
    its size limit, and storage that doesn't answer now."""
    key = f"projects/{instance.job.project_id}/jobs/{instance.job_id}/logs/attempt-{instance.attempt}.log"
    try:
        raw = within(LOG_CHECK_SECONDS, lambda: store.read_tail(key, LOG_CHECK_BYTES))
    except (StorageError, FutureTimeoutError):
        return None
    if not raw:
        return unknown(NO_LOG)
    # A restart on the same machine goes on in the same log: its own end counts, not the one before.
    text = raw.decode("utf-8", errors="replace").rpartition(_RESTARTED)[2]
    ends = list(_ENDED.finditer(text))
    if ends and (said := _WARNED.search(text, ends[-1].end())):
        return lost({"area": area} for area in AREAS if area in said.groups())
    if ends or _FULL.search(text):
        return None
    return unknown(LOG_CUT)


def of_unreported_end(job: ComputeJob) -> dict[str, Any] | None:
    """For a job that Krater itself ends as failed. Its command may have run on a machine that it still has, and that
    machine didn't say what it saved. One that waits in the queue has left its last machine already."""
    if job.kind is not ComputeJobKind.JOB or not job.instances:
        return None
    last = max(job.instances, key=lambda row: row.attempt)
    if last.runner_starts > 0 and last.is_live and last.destroy_requested_at is None:
        return unknown(SILENT)
    return None


# -- What people read --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Trouble:
    #: One or two sentences: "2 output files (1.5 GB) weren't saved."
    text: str
    #: False: files may be missing, and nobody knows.
    certain: bool
    areas: frozenset[str]

    @property
    def label(self) -> str:
        return "Files not saved" if self.certain else "Files may be missing"

    @property
    def clause(self) -> str:
        """The text as it goes on after "Succeeded, but"."""
        return self.text if self.text.startswith("Krater") else self.text[0].lower() + self.text[1:]


_NAMES = {"checkpoints": "checkpoint", "outputs": "output"}


def _what(areas: list[dict[str, Any]]) -> tuple[str, bool]:
    """ "2 output files (1.5 GB) and the end of the log", and whether that is more than one thing."""
    parts = []
    for each in areas:
        if each["area"] == "logs":
            parts.append("the end of the log")
            continue
        name = _NAMES[each["area"]]
        count = each.get("files")
        if count is None:
            parts.append(f"some {name} files")
        else:
            size = f" ({format_size(each['bytes'])})" if each.get("bytes") else ""
            parts.append(f"{count:,} {name} file{'' if count == 1 else 's'}{size}")
    if not parts:
        return "some files", True
    said = parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"
    one = len(parts) == 1 and (areas[0]["area"] == "logs" or areas[0].get("files") == 1)
    return said, not one


def _lost_text(areas: list[dict[str, Any]], where: str = "") -> str:
    said, several = _what(areas)
    text = f"{where}{said} {'were' if several else 'was'}n't saved."
    return text[0].upper() + text[1:]


_UNKNOWN_TEXT = {
    SILENT: "Its machine didn't say whether its last files were saved, so some may be missing.",
    NO_LOG: "Krater has no log of its last run, so its last files may be missing too.",
    LOG_CUT: "The end of its log never reached Krater, so its last files may be missing too.",
}


def _said(job: ComputeJob) -> dict[str, Any]:
    if job.state is ComputeJobState.CANCELLED:
        return {}
    return job.saved_files or {}


def warning(job: ComputeJob) -> Trouble | None:
    """What to say beside the state of this row alone: of a cluster, one machine."""
    said = _said(job)
    if said.get("state") == LOST:
        areas = said.get("areas") or []
        return Trouble(_lost_text(areas), True, frozenset(each["area"] for each in areas))
    if said.get("state") == UNKNOWN:
        return Trouble(_UNKNOWN_TEXT.get(said.get("why"), _UNKNOWN_TEXT[SILENT]), False, frozenset())
    return None


def _numbers(rows: list[ComputeJob]) -> str:
    numbers = [str(row.cluster_number) for row in rows]
    if len(numbers) == 1:
        return f"machine {numbers[0]}"
    return f"machines {', '.join(numbers[:-1])} and {numbers[-1]}"


def _together(rows: list[ComputeJob]) -> list[dict[str, Any]]:
    """The losses of several machines, added up. A kind whose number one of them doesn't know has none."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        for each in _said(row).get("areas") or []:
            total = found.setdefault(each["area"], {"area": each["area"], "files": 0, "bytes": 0})
            for key in ("files", "bytes"):
                known = total.get(key) is not None and each.get(key) is not None
                total[key] = total[key] + each[key] if known else None
    return [found[area] for area in AREAS if area in found]


def whole_warning(job: ComputeJob) -> Trouble | None:
    """What to say beside the state of the job as people see it: for a cluster, of all its machines."""
    if job.cluster is None:
        return warning(job)
    if job.cluster.saving:
        return None  # not all of them have said it yet
    rows = list(job.cluster.members)
    lose = [row for row in rows if _said(row).get("state") == LOST]
    silent = [row for row in rows if _said(row).get("state") == UNKNOWN]
    said = []
    areas = _together(lose)
    if lose:
        said.append(_lost_text(areas, f"on {_numbers(lose)}, "))
    if silent:
        who = _numbers(silent)
        said.append(f"Krater doesn't know whether the last files of {who} were saved, so some may be missing.")
    if not said:
        return None
    return Trouble(" ".join(said), bool(lose), frozenset(each["area"] for each in areas))


def notice(job: ComputeJob) -> dict[str, Any]:
    """What the notice of the job's end carries for its channel (`AUDIT_JOB_ENDED`): nothing when all is well."""
    found = whole_warning(job)
    return {} if found is None else {"unsaved": found.text, "unsaved_certain": found.certain}
