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
        ("a=[true, false]", "", "sweep"),
        ("a=[1,2,]", "", "sweep"),
        ("a=['a','b']", "", "sweep"),
        ('a=["a,b","c]', "", "sweep"),
        ("a=[NaN]", "", "sweep"),
        ("a=[]", "", "sweep"),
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


def test_a_value_with_a_line_break_stays_one_value() -> None:
    values = {"P": ("1\nSEED=2", "c"), "Q": ("a\r\nb",), "R": ("a\u2028b", "x\x85y"), "S": ("a\rb", "é,")}
    text = sweeps.as_text(values)
    assert text.count("\n") == 3 and "\r" not in text and sweeps.parse(text).values == values


def test_numbers_in_a_list_stay_as_typed() -> None:
    assert sweeps.parse("lr=[1e-4, 10, 0.10]").values == {"lr": ("1e-4", "10", "0.10")}


def test_a_machine_without_a_command_is_refused_with_a_sweep_too() -> None:
    spec = replace(SPEC, machine_commands={1: "bash main.sh", 2: " "})
    assert _refused(lambda: sweeps.expand(spec, sweeps.Sweep(count=2))) == {
        "machine_commands": "Enter the command of machine 2."
    }
    with pytest.raises(CLI.JobFileError, match="Machine 2 has an empty command"):
        CLI.expand({"name": "x", "command": "y", "machine_commands": {"1": "z", "2": " "}}, {}, 2)


def test_a_box_or_a_job_without_a_command_cant_be_swept() -> None:
    two = sweeps.Sweep(count=2)
    assert list(_refused(lambda: sweeps.expand(replace(SPEC, kind=ComputeJobKind.BOX), two))) == ["copies"]
    assert list(_refused(lambda: sweeps.expand(replace(SPEC, command=" "), two))) == ["command"]


def test_a_job_that_has_a_sweeps_values_isnt_swept_again() -> None:
    [_, second] = sweeps.expand(SPEC, sweeps.Sweep(count=2))
    assert sweeps.expand(second, sweeps.Sweep()) == [second]  # as it is, run again
    assert list(_refused(lambda: sweeps.expand(second, sweeps.Sweep(count=2)))) == ["command"]
