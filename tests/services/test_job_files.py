"""Job files on the web (`krater.services.job_files`), against the CLI that made them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from krater.services import job_files
from krater.services.errors import ValidationFailed
from tests.cli_modules import cli_module

CLI, JOBFILE = cli_module("main"), cli_module("jobfile")
PROJECT = SimpleNamespace(id="6dca41bc-89aa-43fd-ad93-56d730b94d2d", title="Glass melting")
STARTER = job_files.__file__.replace("\\", "/").rsplit("/", 3)[0] + "/examples/starter/job.toml"


def _load(text: str) -> job_files.Loaded:
    return job_files.load(None, PROJECT, text)


def _refused(text: str) -> str:
    with pytest.raises(ValidationFailed) as refused:
        _load(text)
    return refused.value.errors["job_file"]


def test_every_option_that_the_cli_takes_from_a_file_is_read() -> None:
    parser = CLI._parser().parse_args(["submit"]).submit_parser
    theirs = {key for key in JOBFILE._options(parser) if key not in JOBFILE._NOT_IN_FILE}
    assert set(job_files.FIELDS) | job_files.OTHERS == theirs


def test_the_starters_file_fills_in_the_form() -> None:
    with open(STARTER, encoding="utf-8") as handle:
        loaded = _load(handle.read())
    assert loaded.posted == {
        "kind": "job",
        "interruptible": "on",
        "name": "starter",
        "command": "python train.py --minutes 20",
        "gpu": ["RTX 3060", "RTX 4060 Ti", "RTX 3090"],
        "limit": "0.15",
        "order": "limit",
        "max_runtime_minutes": "45",
        "checkpoint_upload_minutes": "5",
        "data_out_gb": "1",
    }
    assert "choose the folder" in loaded.notes[0] and "“your-project”" in loaded.notes[1]


def test_the_other_options() -> None:
    loaded = _load(
        """
        project = "glass"
        gpu = "L4"
        cpu-only = true
        on-demand = true
        split_model = true
        target = "$0.07"
        max = 1e-1
        expires = "1.5h"
        max-runtime = "2d"
        smoke-minutes = 7
        input = ["a", "b/"]
        [command-for]
        1 = "bash main.sh"
        [sweep]
        LR = [0.001, "a,b"]
        SEED = 3
        """
    )
    assert loaded.notes == []
    posted = loaded.posted
    assert posted["gpu"] == ["L4"] and posted["machine"] == "cpu" and "interruptible" not in posted
    assert (posted["order"], posted["target"], posted["max"]) == ("range", "0.07", "0.1")
    assert (posted["max_wait_minutes"], posted["on_max_wait"], posted["max_runtime_minutes"]) == (
        "90",
        "cancel",
        "2880",
    )
    assert (posted["smoke"], posted["smoke_minutes"], posted["inputs"]) == ("on", "7", "a\nb/")
    assert posted["commands"] == [{"machine": "1", "command": "bash main.sh"}]
    assert posted["sweep"] == 'LR=["0.001", "a,b"]\nSEED=3'


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("", "Paste a job file"),
        ("a = " + "[" * 5000, "isn't valid TOML"),
        ("name =", "isn't valid TOML"),
        ("#" * 70_000, "up to 64 KB"),
        ("follow = true", "'follow', which isn't an option"),
        ("confirm-transfer-cost = true", "isn't an option"),
        ("local-gpu = true", "isn't an option"),
        ("limit = 1\nmax = 2", "not both"),
        ("limit = 'cheap'", "limit must be an amount"),
        ("limit = nan", "limit must be an amount"),
        ("disk = 3.5", "disk must be a whole number"),
        ("name = ['a']", "name must be a single value"),
        ("max-runtime = 'soon'", "max-runtime must be a time"),
        ("max-runtime = 'inf'", "max-runtime must be a time"),
        ("max-runtime = '1e900000'", "max-runtime must be a time"),
        ("max-runtime = '1e999999d'", "max-runtime must be a time"),
        ("max-runtime = '1e-999999d'", "max-runtime must be a time"),
        ("limit = '1e200000000'", "limit must be an amount"),
        ("limit = '" + "1" * 5000 + "'", "limit must be an amount"),
        ("count = " + "9" * 5000, "isn't valid TOML"),
        ("count = 0x" + "f" * 5000, "far too long"),
        ("[sweep]\nx = 0x" + "f" * 5000, "far too long"),
        ("box = 'yes'", "box must be true or false"),
        ("gpu = [1]", "gpu must be a name"),
        ("on-outbid = 'wait'", "one of: move, hold"),
        ("sweep = 1", "[sweep] must be a table"),
        ("[sweep]\nPATH = [1]", "Can't sweep 'PATH'"),
        ("[sweep]\nx = []", "must be a list of values"),
        ("command-for = 'x'", "[command-for] must give"),
    ],
)
def test_what_it_refuses(text, said) -> None:
    assert said in _refused(text)
