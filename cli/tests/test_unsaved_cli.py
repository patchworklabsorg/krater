"""What `krater` says of a job whose last files weren't all stored."""

from __future__ import annotations

import pytest
from test_cli import JOB, PROJECT, _login, _show_ready, fake, http, job_row  # noqa: F401

from krater_cli.main import run

LOST = {"message": "2 output files (1.5 GB) weren't saved.", "certain": True, "areas": ["outputs"]}
MAYBE = {"message": "Krater has no log of its last run.", "certain": False, "areas": []}


def _said(http, fake, unsaved, *command: str) -> tuple[int, list[str]]:  # noqa: F811
    _login(http, [])
    _show_ready(fake, JOB)
    reason = "Finished." if unsaved is None else f"Finished. {unsaved['message']}"
    fake.details[JOB].update(kind="job", state="succeeded", state_reason=reason, exit_code=0, unsaved=unsaved)
    said: list[str] = []
    return run(list(command), http=http, say=said.append), said


def test_show_says_it_and_how_to_go_on(http, fake) -> None:  # noqa: F811
    _, said = _said(http, fake, LOST, "show", JOB)
    assert said[0].endswith("(job): succeeded - Finished. 2 output files (1.5 GB) weren't saved.")
    assert "`krater download 22222222`" in said[1] and "--checkpoints-from 22222222" in said[1]
    _, said = _said(http, fake, None, "show", JOB)
    assert not any("--checkpoints-from" in line for line in said)


@pytest.mark.parametrize(
    "unsaved, mark", [(LOST, "succeeded (files not saved)"), (MAYBE, "succeeded (files may be missing)"), (None, None)]
)
def test_the_list_marks_it(http, fake, unsaved, mark) -> None:  # noqa: F811
    _login(http, [])
    fake.project_jobs[PROJECT] = [{**job_row(JOB, "train", state="succeeded"), "unsaved": unsaved}]
    said: list[str] = []
    assert run(["jobs", PROJECT], http=http, say=said.append) == 0
    assert (mark in said[1]) if mark else ("files" not in said[1])


@pytest.mark.parametrize(
    "unsaved, only, warns", [(LOST, None, True), (LOST, "outputs", True), (LOST, "logs", False), (MAYBE, "logs", True)]
)
def test_a_download_says_when_it_isnt_all(http, fake, tmp_path, unsaved, only, warns) -> None:  # noqa: F811
    code, said = _said(http, fake, unsaved, "download", JOB, str(tmp_path), *(["--only", only] if only else []))
    assert code == 0  # what is there was downloaded, and the command itself did succeed
    assert (unsaved["message"] in said[-1]) is warns


def test_a_download_of_nothing_says_why(http, fake, tmp_path) -> None:  # noqa: F811
    checkpoints = {**LOST, "areas": ["checkpoints"]}
    command = ("download", JOB, str(tmp_path), "--only", "checkpoints")
    code, said = _said(http, fake, checkpoints, *command)
    assert (code, said) == (0, [f"Nothing to download. {LOST['message']}"])
    _, said = _said(http, fake, LOST, *command)
    assert said == ["Nothing to download yet."]  # it lost no checkpoint
