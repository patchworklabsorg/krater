"""A job from a folder of code, with no image to build: the web form's version of `krater submit --code`.

The browser stores the folder as the project input `code/<hash>/` (`static/js/code-folder.js`, with the hash of its
content, as `krater_cli.code` does), and the job's command runs inside it, on a stock image. `wrap` writes the same
command as the CLI, which `tests/services/test_code_folders.py` checks.
"""

from __future__ import annotations

import re
from dataclasses import replace

from krater.compute import runner_api
from krater.models import ComputeJobKind, Project
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from krater.storage import ObjectStore

#: The folder of the project's inputs that code goes under, one folder for each version of it.
PREFIX = "code"
_DIGEST = re.compile(r"[0-9a-f]{16}\Z")
#: Stops with a plain error when the image has no Python, instead of "python: not found" deep in a log.
NEEDS_PYTHON = (
    "{ command -v python >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1 || "
    '{ echo "krater: this image has no Python; use one that does, such as the default" >&2; exit 127; }; }'
)
#: PIP_BREAK_SYSTEM_PACKAGES lets pip install into an image whose Python is the system's own.
REQUIREMENTS = "PIP_BREAK_SYSTEM_PACKAGES=1 pip install --quiet --no-cache-dir -r requirements.txt"
_WRAPPED = re.compile(
    rf'cd "\$KRATER_INPUT_DIR/{PREFIX}/([0-9a-f]{{16}})"'
    rf"(?: && {re.escape(NEEDS_PYTHON)})?(?: && {re.escape(REQUIREMENTS)})?"
    r"(?: \|\| exit; | && )(.+)\Z",  # with && until 2026-12-25, and from an older CLI
    re.DOTALL,
)


def input_name(digest: str) -> str:
    return f"{PREFIX}/{digest}/"


def wrap(command: str, digest: str, *, requirements: bool) -> str:
    """The job's command: into the folder, a plain error when the image has no Python, its requirements.txt if there
    is one, then the member's own. `|| exit` and not `&&`: of a command with several lines, that would skip only the
    first when something before it fails, and the job could end as a success."""
    parts = [f'cd "$KRATER_INPUT_DIR/{PREFIX}/{digest}"']
    if requirements or re.search(r"\bpython3?\b|\bpip3?\b", command):
        parts.append(NEEDS_PYTHON)
    if requirements:
        parts.append(REQUIREMENTS)
    return f"{' && '.join(parts)} || exit; {command}"


def unwrap(command: str | None) -> tuple[str, str] | None:
    """The folder's hash and the member's own command, of a command that `wrap` wrote; None for any other."""
    found = _WRAPPED.match(command or "")
    return (found[1], found[2]) if found else None


def apply(store: ObjectStore, project: Project, spec: JobSpec, digest: str) -> JobSpec:
    """`spec` run inside the stored folder with this hash. Raises `ValidationFailed`."""
    if spec.kind is ComputeJobKind.BOX:
        raise ValidationFailed({"code": "A folder of code is for jobs; a box keeps its own /workspace."})
    if spec.definition_id is not None or spec.sif_id is not None:
        raise ValidationFailed(
            {"code": "A folder of code runs on a container image. With your own software, name it as an input instead."}
        )
    if not (spec.command and spec.command.strip()):
        raise ValidationFailed({"command": "Enter the command to run inside the folder, such as python train.py."})
    if any(f"$KRATER_INPUT_DIR/{PREFIX}/" in text for text in (spec.command, *spec.machine_commands.values())):
        raise ValidationFailed({"command": "This command goes into a folder of code already. Take that part out."})
    if not _DIGEST.match(digest):
        raise ValidationFailed({"code": "The folder isn't uploaded yet. Choose it again, and wait until it is."})
    name = input_name(digest)
    prefix = runner_api.inputs_prefix(project.id) + name
    stored = {item.key[len(prefix) :] for item in store.list_prefix(prefix)}
    if not stored:
        raise ValidationFailed({"code": "Krater doesn't have this folder any more. Choose it again."})
    requirements = "requirements.txt" in stored
    command = wrap(spec.command, digest, requirements=requirements)
    own = {  # an empty one stays empty, for the job's own checks to refuse
        number: wrap(text, digest, requirements=requirements) if text.strip() else text
        for number, text in spec.machine_commands.items()
    }
    inputs = spec.inputs if name in spec.inputs else (*spec.inputs, name)
    return replace(spec, command=command, machine_commands=own, inputs=inputs)


def as_posted(posted: dict) -> dict:
    """The form's fields of a job that runs in a folder, with the folder and the member's own command apart."""
    found = unwrap(posted.get("command"))
    rows = posted.get("commands") or []
    own = [unwrap(row["command"]) for row in rows]
    # Until 2026-12-25 a machine's own command ran outside the folder. Such a job keeps its commands as they are.
    if found is None or any(each is None or each[0] != found[0] for each in own):
        return posted
    digest, command = found
    inputs = [name for name in posted.get("inputs", "").splitlines() if name != input_name(digest)]
    apart = {**posted, "code": digest, "command": command, "inputs": "\n".join(inputs)}
    if rows:
        apart["commands"] = [{**row, "command": text} for row, (_, text) in zip(rows, own, strict=True)]
    return apart


__all__ = ["NEEDS_PYTHON", "PREFIX", "apply", "as_posted", "input_name", "unwrap", "wrap"]
