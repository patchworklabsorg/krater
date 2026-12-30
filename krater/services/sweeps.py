"""Several jobs from one form: copies of a job, and a sweep over values (`krater submit --count --sweep`).

One job for each combination of the values, times the copies. Krater's jobs have no environment of their own, so each
job's command starts with `export KRATER_SWEEP_INDEX=<n> <name>=<value> ...;`: its page shows exactly what it ran with.
Each job's name gets `-<n>`.

The `krater` command does the same on the member's side (`krater_cli.jobfile`), since `krater run` needs it without a
Krater, and since the released versions do. `tests/services/test_sweeps.py` keeps the two in step.
"""

from __future__ import annotations

import itertools
import json
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeEvent, ComputeJob, ComputeJobKind
from krater.services.errors import ValidationFailed

if TYPE_CHECKING:
    from krater.services.compute_jobs import JobSpec

#: The most jobs one submit queues: a typo in a sweep shouldn't spend a project's budget.
MAX_JOBS = 100
INDEX_VAR = "KRATER_SWEEP_INDEX"
_VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_EXPORTS = f"export {INDEX_VAR}="


@dataclass(frozen=True)
class Sweep:
    """`count` copies of a job for each combination of `values`, by variable name."""

    values: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    count: int = 1

    @property
    def jobs(self) -> int:
        total = self.count
        for values in self.values.values():
            total *= len(values)
        return total

    @property
    def is_one_job(self) -> bool:
        return not self.values and self.count == 1


def parse(text: str, count: str = "") -> Sweep:
    """The form's fields: `NAME=value1,value2` on each line of `text`, and how many copies ("" for one). A value with a
    comma in it needs a JSON list: `NAME=["a,b", "c"]`. Raises `ValidationFailed`."""
    values: dict[str, tuple[str, ...]] = {}
    for line in text.split("\n"):
        if not line.strip():
            continue
        name, sep, raw = line.partition("=")
        if (items := _items(raw)) is None:
            raise ValidationFailed(
                {"sweep": f'{name.strip()}: a list in [ ] needs its texts in double quotes, as in ["a,b", "c"].'}
            )
        if not sep or not items:
            raise ValidationFailed({"sweep": f"Write '{line.strip()}' as NAME=value1,value2."})
        name = check_name(name.strip())
        if name in values:
            raise ValidationFailed({"sweep": f"{name} is there twice. Put all its values on one line."})
        values[name] = items
    copies = count.strip() or "1"
    if not copies.isascii() or not copies.isdigit() or not 1 <= int(copies[:9]) <= MAX_JOBS:
        raise ValidationFailed({"copies": f"Choose 1 to {MAX_JOBS} copies."})
    sweep = Sweep(values, int(copies))
    if sweep.jobs > MAX_JOBS:
        raise ValidationFailed({"sweep": f"That is {sweep.jobs:,} jobs. Queue at most {MAX_JOBS} at once."})
    return sweep


def _items(raw: str) -> tuple[str, ...] | None:
    """The values, or None for a list that isn't one: read as text, `[true, false]` would queue a job with `[true`."""
    if raw.strip().startswith("["):
        try:
            items = json.loads(raw, parse_int=str, parse_float=str)  # as they were typed
        except (ValueError, RecursionError):
            return None
        return tuple(items) if isinstance(items, list) and all(isinstance(each, str) for each in items) else None
    return tuple(each.strip() for each in raw.split(",") if each.strip())


def check_name(name: str) -> str:
    if not _VAR.match(name) or name.upper().startswith("KRATER_") or name in ("PATH", "HOME"):
        raise ValidationFailed(
            {"sweep": f"Can't sweep '{name}': use a name of letters, digits and _ that isn't PATH, HOME or KRATER_..."}
        )
    return name


def as_text(values: Mapping[str, tuple[str, ...]]) -> str:
    """`values` as `parse` reads them."""
    lines = []
    for name, items in values.items():
        plain = ",".join(items)
        # A field of a page has lines, so a value with a line break goes in a list too, which escapes it.
        fits = _items(plain) == tuple(items) and "\n" not in plain and "\r" not in plain
        lines.append(f"{name}={plain if fits else json.dumps(list(items), ensure_ascii=False)}")
    return "\n".join(lines)


def expand(spec: JobSpec, sweep: Sweep) -> list[JobSpec]:
    """Each job to queue. Without a sweep, `spec` itself. Raises `ValidationFailed`."""
    if sweep.is_one_job:
        return [spec]
    if spec.kind is ComputeJobKind.BOX:
        raise ValidationFailed({"copies": "Copies and sweeps are for jobs, not boxes."})
    if not (spec.command and spec.command.strip()):
        raise ValidationFailed({"command": "Enter the command to run: a sweep's values reach it as variables."})
    for number, command in spec.machine_commands.items():
        if not command.strip():  # here, before the values go in front of it
            raise ValidationFailed({"machine_commands": f"Enter the command of machine {number}."})
    if any(text.lstrip().startswith(_EXPORTS) for text in (spec.command, *spec.machine_commands.values())):
        # "Run again" on one job of a sweep: its own values would win over the new ones, in every copy.
        raise ValidationFailed(
            {"command": f"This command has the values of one job of a sweep. Take out its first part, `{_EXPORTS}…;`."}
        )
    combinations = itertools.product(*sweep.values.values())
    jobs = []
    for index, (combination, _) in enumerate(itertools.product(combinations, range(sweep.count))):
        variables = {INDEX_VAR: str(index), **dict(zip(sweep.values, combination, strict=True))}
        exports = " ".join(f"{name}={shlex.quote(value)}" for name, value in variables.items())
        jobs.append(
            replace(
                spec,
                name=f"{spec.name.strip()}-{index}",
                command=f"export {exports}; {spec.command}",
                machine_commands={
                    number: f"export {exports}; {command}" for number, command in spec.machine_commands.items()
                },
            )
        )
    return jobs


#: Where the "queued" event of a sweep's smoke test keeps the whole sweep, so that "Run again" can queue it.
_KEPT = "smoke_of_sweep"


def keep(spec: JobSpec, sweep: Sweep) -> dict[str, Any]:
    """For the payload of the one job that a smoke test of `sweep` runs: what the form had."""
    return {
        _KEPT: {
            "name": spec.name.strip(),
            "command": spec.command,
            "machine_commands": {str(number): text for number, text in spec.machine_commands.items()},
            "copies": sweep.count,
            "sweep": as_text(sweep.values),
            "jobs": sweep.jobs,
        }
    }


def kept(session: Session, job: ComputeJob) -> dict[str, Any] | None:
    """What `keep` wrote for `job`, or None for any other job. On several machines, the first one has it."""
    if job.cluster is not None:
        job = job.cluster.members[0]
    payloads = session.scalars(
        sa.select(ComputeEvent.payload).where(ComputeEvent.job_id == job.id, ComputeEvent.kind == "queued")
    )
    return next((payload[_KEPT] for payload in payloads if payload.get(_KEPT)), None)


__all__ = ["INDEX_VAR", "MAX_JOBS", "Sweep", "as_text", "check_name", "expand", "keep", "kept", "parse"]
