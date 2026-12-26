"""Job files (`krater submit -f job.toml`) on the web: the job form filled in from one, and a job written as one.

A job file holds `krater submit`'s options under their long names, `project` and a `[sweep]` table
(`cli/src/krater_cli/jobfile.py`; docs/compute/cli.md). `tests/services/test_job_files.py` checks that every option the
CLI takes from a file is read here too, and that a file written here queues the same job with the CLI.
"""

from __future__ import annotations

import json
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session

from krater.compute import sif_upload
from krater.models import ComputeEscalation, ComputeOutbid, Project
from krater.services import definition_files, sweeps, workspaces
from krater.services.errors import ValidationFailed

MAX_BYTES = 64 * 1024
_FIELD = "job_file"


def _wrong(message: str) -> ValidationFailed:
    return ValidationFailed({_FIELD: message})


@dataclass
class Loaded:
    """The form's fields, as it posts them, and what the member should know about the file."""

    posted: dict[str, Any]
    notes: list[str] = field(default_factory=list)


# -- Reading ---------------------------------------------------------------------------------------------------------


def _written(key: str, value: Any) -> str:
    try:
        return str(value)
    except ValueError:  # Python writes no whole number of more than 4,300 digits
        raise _wrong(f"{key} has a number that is far too long.") from None


def _text(key: str, value: Any) -> str:
    if isinstance(value, dict | list | bool):
        raise _wrong(f"{key} must be a single value.")
    return _written(key, value)


def _whole(key: str, value: Any) -> str:
    text = _text(key, value).strip()
    if not text.lstrip("-").isdecimal():
        raise _wrong(f"{key} must be a whole number.")
    return text


def _decimal(text: str) -> Decimal | None:
    """The number, unless it is so large or so small that only writing it out would take minutes."""
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() and abs(number.adjusted()) <= 12 and len(text) <= 40 else None


def _amount(key: str, value: Any) -> str:
    if (amount := _decimal(_text(key, value).strip().lstrip("$").strip())) is None:
        raise _wrong(f"{key} must be an amount in dollars, such as 0.12.")
    return format(amount, "f")


def _minutes(key: str, value: Any) -> str:
    text = _text(key, value).strip().lower()
    units = {"m": 1, "h": 60, "d": 24 * 60}
    number, unit = (text[:-1], units[text[-1]]) if text[-1:] in units else (text, 1)
    if (count := _decimal(number)) is None:
        raise _wrong(f"{key} must be a time such as 90m, 12h or 2d.")
    return str(int(count * unit))


def _flag(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise _wrong(f"{key} must be true or false.")
    return value


def _names(key: str, value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    if not all(isinstance(each, str) for each in values):
        raise _wrong(f"{key} must be a name or a list of names.")
    return values


def _provider(key: str, value: Any) -> str:
    return _text(key, value).strip().lower()


def _one_of(choices: type[ComputeEscalation] | type[ComputeOutbid]) -> Callable[[str, Any], str]:
    def read(key: str, value: Any) -> str:
        if value not in [each.value for each in choices]:
            raise _wrong(f"{key} must be one of: {', '.join(each.value for each in choices)}.")
        return value

    return read


#: The options that are one field of the form each: the field, and how its value is read.
FIELDS: dict[str, tuple[str, Callable[[str, Any], Any]]] = {
    "name": ("name", _text),
    "image": ("image", _text),
    "command": ("command", _text),
    "machines": ("machines", _whole),
    "gpu": ("gpu", _names),
    "min_vram": ("min_vram", _whole),
    "gpus": ("num_gpus", _whole),
    "cores": ("cpu_cores", _whole),
    "memory": ("memory_gb", _whole),
    "disk": ("disk_gb", _whole),
    "limit": ("limit", _amount),
    "target": ("target", _amount),
    "max": ("max", _amount),
    "max_wait": ("max_wait_minutes", _minutes),
    "on_max_wait": ("on_max_wait", _one_of(ComputeEscalation)),
    "on_outbid": ("on_outbid", _one_of(ComputeOutbid)),
    "max_runtime": ("max_runtime_minutes", _minutes),
    "provider": ("provider", _provider),
    "max_spend": ("max_spend", _amount),
    "data_in": ("data_in_gb", _whole),
    "data_out": ("data_out_gb", _whole),
    "checkpoint_upload": ("checkpoint_upload_minutes", _whole),
    "checkpoints_from": ("checkpoints_from", _text),
    "model": ("model", _text),
    "count": ("copies", _whole),
    "new_workspace": ("workspace_name", _text),
}
#: The options that need more than that (`_rest`).
OTHERS = frozenset(
    {
        "project",
        "code",
        "definition",
        "sif",
        "command_for",
        "box",
        "cpu_only",
        "on_demand",
        "expires",
        "input",
        "split_model",
        "smoke",
        "smoke_minutes",
        "workspace",
        "end_holder",
        "sweep",
    }
)


def load(session: Session, project: Project, text: str) -> Loaded:
    """The job form's fields from the text of a job file. The values are checked when the form is sent, like any
    others. Raises `ValidationFailed` for `job_file`."""
    if not text.strip():
        raise _wrong("Paste a job file, or load one from your computer.")
    if len(text.encode()) > MAX_BYTES:
        raise _wrong(f"A job file can be up to {MAX_BYTES // 1024} KB.")
    try:
        raw = tomllib.loads(text.replace("\r\n", "\n"))
    except (ValueError, RecursionError) as exc:  # a ValueError also for a number of thousands of digits
        raise _wrong(f"This isn't valid TOML: {str(exc) or 'it nests too deep'}.") from None
    data: dict[str, Any] = {}
    for key, value in raw.items():
        name = key.replace("-", "_")
        if name not in FIELDS and name not in OTHERS:
            raise _wrong(f"The job file has '{key}', which isn't an option of krater submit.")
        data[name] = value
    posted: dict[str, Any] = {"kind": "job", "interruptible": "on", "gpu": []}
    for name, (form_field, read) in FIELDS.items():
        if name in data:
            posted[form_field] = read(name.replace("_", "-"), data[name])
    if "limit" in data and ("target" in data or "max" in data):
        raise _wrong("Give limit, or target with max, not both.")
    if "max" in posted:
        posted["limit"] = posted["max"]  # the one price that the form has where nobody bids
    posted["order"] = "range" if "target" in data or "max" in data else "limit"
    loaded = Loaded(posted)
    _rest(session, project, data, loaded)
    return loaded


def _rest(session: Session, project: Project, data: dict[str, Any], loaded: Loaded) -> None:
    posted, notes = loaded.posted, loaded.notes

    def flag(name: str) -> bool:
        return name in data and _flag(name.replace("_", "-"), data[name])

    if flag("box"):
        posted["kind"] = "box"
    if flag("cpu_only"):
        posted["machine"] = "cpu"
    if flag("on_demand"):
        del posted["interruptible"]
    if flag("split_model"):
        posted["split_model"] = "on"
    if flag("end_holder"):
        posted["end_holder"] = "on"
    if "smoke_minutes" in data:
        posted.update(smoke="on", smoke_minutes=_whole("smoke-minutes", data["smoke_minutes"]))
    elif flag("smoke"):
        posted["smoke"] = "on"
    if "expires" in data:
        posted.update(max_wait_minutes=_minutes("expires", data["expires"]), on_max_wait="cancel")
    if "input" in data:
        posted["inputs"] = "\n".join(_names("input", data["input"]))
    if "command_for" in data:
        own = data["command_for"]
        if not isinstance(own, dict) or not all(isinstance(text, str) for text in own.values()):
            raise _wrong('[command-for] must give commands by machine number, like 1 = "bash main.sh".')
        posted["commands"] = [{"machine": number, "command": text} for number, text in own.items()]
    if "sweep" in data:
        posted["sweep"] = _sweep(data["sweep"])
    if "definition" in data:
        posted["definition"] = _definition(session, project, _whole("definition", data["definition"]))
    if "sif" in data:
        try:
            posted["sif"] = str(sif_upload.find(session, project, _text("sif", data["sif"])))
        except ValidationFailed as exc:
            raise _wrong(" ".join(exc.errors.values())) from None
    if "workspace" in data:
        named = _text("workspace", data["workspace"])
        if (found := workspaces.find(session, project, named)) is None:
            raise _wrong(f"The project has no workspace {named!r}.")
        posted["workspace"] = str(found.id)
    if "code" in data:
        notes.append(
            f'The file runs a folder of code, code = "{_text("code", data["code"])}". A web page can\'t open it by '
            "itself: choose the folder under What to run."
        )
    if "project" in data:
        named = _text("project", data["project"]).strip()
        same = str(project.id).startswith(named.lower()) or named.casefold() in (project.title or "").casefold()
        if named and not same:
            notes.append(f"The file names the project “{named}”. This form queues the job for this project.")


def _sweep(table: Any) -> str:
    if not isinstance(table, dict):
        raise _wrong("[sweep] must be a table: name = [values].")
    values = {}
    for name, given in table.items():
        items = given if isinstance(given, list) else [given]
        if not items or not all(isinstance(v, str | int | float) and not isinstance(v, bool) for v in items):
            raise _wrong(f"[sweep] {name} must be a list of values.")
        try:
            values[sweeps.check_name(name)] = tuple(_written(name, v) for v in items)
        except ValidationFailed as exc:
            raise _wrong(" ".join(exc.errors.values())) from None
    return sweeps.as_text(values)


def _definition(session: Session, project: Project, version: str) -> str:
    for each in definition_files.for_project(session, project):
        if str(each.version) == version:
            return str(each.id)
    raise _wrong(f"The project has no definition file version {version}.")


# -- Writing ---------------------------------------------------------------------------------------------------------


def _string(value: str) -> str:
    """A TOML string: JSON's, which escapes all that TOML asks for but DEL."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_value(each) for each in value) + "]"
    return value if isinstance(value, _Number) else _string(value)


class _Number(str):
    """A number, written as it is."""


_NUMBERS = frozenset(name for name, (_, read) in FIELDS.items() if read in (_whole, _amount, _minutes))


def dump(session: Session, project: Project, posted: dict[str, Any]) -> str:
    """A job file with the job form's fields, for `krater submit -f`."""
    data: dict[str, Any] = {"project": str(project.id)}
    skipped = {"image"} if posted.get("definition") or posted.get("sif") else set()
    skipped |= {"target", "max"} if posted.get("order") == "limit" else {"limit"}
    if posted.get("machine") == "cpu":
        data["cpu_only"] = True
        skipped |= {"gpu", "min_vram", "gpus"}
    for name, (form_field, _) in FIELDS.items():
        value = posted.get(form_field)
        if value and name not in skipped and not (name in ("count", "machines") and value == "1"):
            data[name] = _Number(value) if name in _NUMBERS else value
    if posted.get("kind") == "box":
        data["box"] = True
    if posted.get("interruptible") != "on":
        data["on_demand"] = True
    for name in ("split_model", "smoke"):
        if posted.get(name):
            data[name] = True
    if posted.get("smoke"):
        data["smoke_minutes"] = _Number(posted["smoke_minutes"])
    if inputs := posted.get("inputs", "").split("\n"):
        data["input"] = [name for name in inputs if name]
    if posted.get("definition"):
        found = definition_files.get(session, project, uuid.UUID(posted["definition"]))
        data["definition"] = _Number(found.version)
    if posted.get("sif"):
        data["sif"] = posted["sif"]
    if posted.get("workspace"):
        data["workspace"] = posted["workspace"]
    lines = [f"{name.replace('_', '-')} = {_value(value)}" for name, value in data.items() if value != []]
    if posted.get("commands"):
        lines += ["", "[command-for]"]
        lines += [f"{_string(row['machine'])} = {_string(row['command'])}" for row in posted["commands"]]
    if posted.get("sweep"):
        lines += ["", "[sweep]"]
        lines += [f"{name} = {_value(items)}" for name, items in sweeps.parse(posted["sweep"]).values.items()]
    return "\n".join(lines) + "\n"


__all__ = ["FIELDS", "Loaded", "OTHERS", "dump", "load"]
