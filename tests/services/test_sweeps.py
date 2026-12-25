"""Copies and sweeps (`krater.services.sweeps`), in step with what `krater submit --count --sweep` queues."""

from __future__ import annotations

from dataclasses import replace

import pytest

from krater.models import ComputeJobKind
from krater.services import sweeps
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from tests.cli_modules import cli_module

SPEC = JobSpec(name="train", image="ubuntu:24.04", target_microusd=1, max_microusd=1, command="python train.py")


CLI = cli_module("jobfile")


def _refused(run) -> dict[str, str]:
    with pytest.raises(ValidationFailed) as refused:
        run()
    return refused.value.errors


@pytest.mark.parametrize(
    ("lines", "count"),
    [
        ([], 1),
        ([], 3),
        (["lr=0.001,3e-4"], 1),
        (["lr=0.001, 3e-4 ,", "SEED=1,2,3"], 2),
        (["name=a b,it's,$HOME,;rm,=x"], 1),
        (["one=x"], 1),
    ],
)
@pytest.mark.parametrize("own", [{}, {2: "bash worker.sh"}])
def test_it_queues_what_the_cli_does(lines, count, own) -> None:
    spec = replace(SPEC, machine_commands=own)
    body = {"name": spec.name, "command": spec.command, "machine_commands": own}

    ours = sweeps.expand(spec, sweeps.parse("\n".join(lines), str(count)))
    theirs = [body for body, _ in CLI.expand(body, CLI.sweep_values(lines, {}), count)]

    assert [
        {"name": job.name, "command": job.command, "machine_commands": dict(job.machine_commands)} for job in ours
    ] == theirs
    assert len(ours) == sweeps.parse("\n".join(lines), str(count)).jobs


def test_its_limits_are_the_clis() -> None:
    assert (sweeps.MAX_JOBS, sweeps.INDEX_VAR) == (CLI.MAX_SWEEP_JOBS, CLI.INDEX_VAR)
    for name in ("PATH", "HOME", "krater_x", "1a", "a-b", "", "a b", "é", "ok_1"):
        try:
            CLI._var(name)
        except CLI.JobFileError:
            assert "sweep" in _refused(lambda name=name: sweeps.check_name(name))
        else:
            assert sweeps.check_name(name) == name


@pytest.mark.parametrize(
    ("text", "count", "field"),
    [
        ("lr", "", "sweep"),
        ("lr=", "", "sweep"),
        ("lr=,", "", "sweep"),
        ("=1", "", "sweep"),
        ("lr=1\nlr=2", "", "sweep"),
        ("a=" + ",".join("x" * 11) + "\nb=" + ",".join("y" * 10), "", "sweep"),
        ("a=1,2", "51", "sweep"),
        ("", "0", "copies"),
        ("", "101", "copies"),
        ("", "-1", "copies"),
        ("", "two", "copies"),
        ("", "²", "copies"),
        ("", "9" * 5000, "copies"),
    ],
)
def test_what_it_refuses(text, count, field) -> None:
    assert list(_refused(lambda: sweeps.parse(text, count))) == [field]


def test_a_value_with_a_comma_goes_in_a_list() -> None:
    values = {"PROMPT": ("a,b", "c"), "N": ("1", "2"), "P": ("[x]", " y")}
    text = sweeps.as_text(values)
    assert text.splitlines()[1] == "N=1,2"
    assert sweeps.parse(text).values == values


def test_a_box_or_a_job_without_a_command_cant_be_swept() -> None:
    two = sweeps.Sweep(count=2)
    assert list(_refused(lambda: sweeps.expand(replace(SPEC, kind=ComputeJobKind.BOX), two))) == ["copies"]
    assert list(_refused(lambda: sweeps.expand(replace(SPEC, command=" "), two))) == ["command"]


def test_a_job_that_has_a_sweeps_values_isnt_swept_again() -> None:
    [_, second] = sweeps.expand(SPEC, sweeps.Sweep(count=2))
    assert sweeps.expand(second, sweeps.Sweep()) == [second]  # as it is, run again
    assert list(_refused(lambda: sweeps.expand(second, sweeps.Sweep(count=2)))) == ["command"]
