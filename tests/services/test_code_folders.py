"""A job from a folder of code (`krater.services.code_folders`): the CLI's command, and what is refused."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from krater.models import ComputeJobKind
from krater.services import code_folders
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from krater.storage import FakeObjectStore
from tests.cli_modules import cli_module

CLI = cli_module("code")
DIGEST = "0123456789abcdef"
SPEC = JobSpec(name="train", image="ubuntu:24.04", target_microusd=1, max_microusd=1, command="python train.py")
PROJECT = SimpleNamespace(id=uuid.uuid4())


def _store(*names: str) -> FakeObjectStore:
    store = FakeObjectStore()
    for name in names:
        store.put(f"projects/{PROJECT.id}/inputs/code/{DIGEST}/{name}", content_type="", size_bytes=1)
    return store


@pytest.mark.parametrize("requirements", [False, True])
@pytest.mark.parametrize("command", ["python train.py", "./run.sh", "pip3 list; ./x", "a && b\nc"])
def test_the_command_is_the_clis(command, requirements) -> None:
    files = [("", "train.py")] + ([("", "requirements.txt")] if requirements else [])
    theirs = CLI.Code(folder="x", files=files, digest=DIGEST, size=1)

    spec = code_folders.apply(_store(*(rel for _, rel in files)), PROJECT, replace(SPEC, command=command), DIGEST)

    assert spec.command == theirs.command(command) and spec.inputs == (theirs.input_name,)
    assert code_folders.unwrap(spec.command) == (DIGEST, command)


def test_run_again_has_the_folder_and_the_command_apart() -> None:
    spec = code_folders.apply(_store("train.py"), PROJECT, replace(SPEC, inputs=("data/",)), DIGEST)
    posted = {"command": spec.command, "inputs": "\n".join(spec.inputs), "name": "x"}
    assert code_folders.as_posted(posted) == {
        "command": SPEC.command,
        "inputs": "data/",
        "name": "x",
        "code": DIGEST,
    }
    for command in (None, "", "python train.py", 'cd "$KRATER_INPUT_DIR/starter" && python train.py'):
        assert code_folders.as_posted({"command": command}) == {"command": command}


@pytest.mark.parametrize(
    ("change", "digest", "field"),
    [
        ({}, "not-uploaded", "code"),
        ({}, "../../../../x", "code"),
        ({}, "f" * 16, "code"),
        ({"kind": ComputeJobKind.BOX}, DIGEST, "code"),
        ({"sif_id": uuid.uuid4()}, DIGEST, "code"),
        ({"definition_id": uuid.uuid4()}, DIGEST, "code"),
        ({"command": " "}, DIGEST, "command"),
        ({"command": f'cd "$KRATER_INPUT_DIR/code/{DIGEST}" && x'}, DIGEST, "command"),
    ],
)
def test_what_it_refuses(change, digest, field) -> None:
    with pytest.raises(ValidationFailed) as refused:
        code_folders.apply(_store("train.py"), PROJECT, replace(SPEC, **change), digest)
    assert list(refused.value.errors) == [field]


@pytest.mark.parametrize("command", ["echo one\necho two", "echo one; echo two"])
def test_nothing_of_the_command_runs_when_its_setup_fails(tmp_path, command) -> None:
    if (shell := shutil.which("sh")) is None:
        pytest.skip("no sh here")
    folder = tmp_path / "code" / DIGEST

    def run() -> subprocess.CompletedProcess:
        environ = {**os.environ, "KRATER_INPUT_DIR": tmp_path.as_posix()}
        text = code_folders.wrap(command, DIGEST, requirements=False)
        return subprocess.run([shell, "-c", text], env=environ, capture_output=True, text=True, timeout=30)

    missing = run()
    assert missing.returncode != 0 and missing.stdout == ""
    folder.mkdir(parents=True)
    ran = run()
    assert ran.returncode == 0 and ran.stdout.split() == ["one", "two"]


def test_a_command_that_an_older_cli_wrote_is_still_read() -> None:
    for between in ("", f" && {code_folders.NEEDS_PYTHON}", f" && {code_folders.REQUIREMENTS}"):
        old = f'cd "$KRATER_INPUT_DIR/code/{DIGEST}"{between} && python train.py && echo done'
        assert code_folders.unwrap(old) == (DIGEST, "python train.py && echo done")


def test_each_machines_own_command_runs_in_the_folder_too() -> None:
    spec = replace(SPEC, machines=3, machine_commands={1: "python main.py", 3: " "})
    ran = code_folders.apply(_store("train.py", "requirements.txt"), PROJECT, spec, DIGEST)
    assert ran.machine_commands == {1: code_folders.wrap("python main.py", DIGEST, requirements=True), 3: " "}

    rows = [{"machine": "1", "command": ran.machine_commands[1]}]
    posted = {"command": ran.command, "commands": rows, "inputs": f"code/{DIGEST}/"}
    assert code_folders.as_posted(posted) == {
        "command": SPEC.command,
        "commands": [{"machine": "1", "command": "python main.py"}],
        "inputs": "",
        "code": DIGEST,
    }
    # A job from before that: it is queued again as it ran.
    old = {**posted, "commands": [{"machine": "1", "command": "python main.py"}]}
    assert code_folders.as_posted(old) == old


def test_a_machines_command_that_is_in_a_folder_already_is_refused() -> None:
    spec = replace(SPEC, machines=2, machine_commands={2: f'cd "$KRATER_INPUT_DIR/code/{DIGEST}" && x'})
    with pytest.raises(ValidationFailed) as refused:
        code_folders.apply(_store("train.py"), PROJECT, spec, DIGEST)
    assert "command" in refused.value.errors
