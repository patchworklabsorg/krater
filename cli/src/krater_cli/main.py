"""`krater`: Krater Compute from a terminal.

    krater login                      # Ganymede's Krater; --url https://... for another
    krater projects                              (--all includes finished ones)
    krater submit <project> --name train --image ghcr.io/me/train:v3 --command "python train.py" \\
        --gpu "RTX 4090" --target 0.30 --max 0.45 --max-runtime 240
    krater jobs <project>
    krater show <job>
    krater logs <job>                            (what the command printed; -f follows it)
    krater wait <job>                            (until it's done; exits with its exit code)
    krater download <job> results/               (its outputs, checkpoints and logs)
    krater files <project>                       (everything the project stores, against its quota)
    krater delete-files <job> [checkpoints/step-100/ ...]   (a finished job's stored files, or some, for good)
    krater workspaces download <project> <workspace> ws/   (a box's saved /workspace, as it was)
    krater ssh <job> -- -L 8888:localhost:8888
    krater open <job|project>                    (the web page)
    krater secrets set <project> HF_TOKEN        (reads the value from stdin, or asks without echoing it)
    krater prices [--gpu 4090] [--all]

A <project> is its id, the first characters of it (4 or more), or part of its title. A <job> is its id, the first
4+ characters of it as the tables show, or its name. Prices are full hourly cost in dollars (GPU plus disk), and `--target 0.07`
or `--target '$0.07'` both work. `--json` prints Krater's answer as JSON (with the full ids).
"""

from __future__ import annotations

import argparse
import fnmatch
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable, Sequence
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from urllib.parse import quote, urlencode

import httpx

from krater_cli import __version__, auth, follow, jobfile, local, private_keys, resolve, shell, store
from krater_cli import code as code_mod
from krater_cli import init as init_mod
from krater_cli.api import Krater, KraterError
from krater_cli.resolve import ResolveError, short

ESCALATIONS = ("keep_waiting", "raise_bid", "on_demand", "cancel")
OUTBID = ("move", "hold")
#: Projects that can't run anything any more; `krater projects` hides them unless asked.
FINISHED_PROJECTS = frozenset({"withdrawn", "completed"})
#: The web UI says "interruptible" and "on demand"; the API says `bid` and `ondemand`.
RENTAL_WORDS = {"bid": "interruptible", "ondemand": "on demand"}
#: How long `wait --timeout` gives up with: GNU timeout(1)'s code, so it can't be mistaken for the job's own failure.
TIMED_OUT = 124
#: `logs --machine all`: machines count from 1.
ALL_MACHINES = 0
INTERRUPTED = 130


#: Ganymede's Krater. Staging and local copies pass --url or set $KRATER_URL.
DEFAULT_URL = "https://krater.patchworklabs.org"
#: `krater submit`'s defaults, applied after a job file: an option's argparse default is None, so a file's value
#: isn't mistaken for one the member typed.
SUBMIT_DEFAULTS = {
    "gpus": 1,
    "disk": 32,
    "max_wait": 12 * 60,
    "on_max_wait": "keep_waiting",
    "max_runtime": 8 * 60,
    "count": 1,
}
#: A smoke test's length when `--smoke` gives none, in minutes (Krater's `krater.services.smoke`).
DEFAULT_SMOKE_MINUTES = 5


def _duration(text: str) -> int:
    """Minutes from `90m`, `12h`, `2d` or a bare number of minutes."""
    cleaned = text.strip().lower()
    units = {"m": 1, "h": 60, "d": 24 * 60}
    number, unit = (cleaned[:-1], units[cleaned[-1]]) if cleaned[-1:] in units else (cleaned, 1)
    try:
        minutes = int(Decimal(number) * unit)
    except (InvalidOperation, ValueError, OverflowError):  # "nan" and "inf" are numbers to Decimal
        raise argparse.ArgumentTypeError(f"{text!r} isn't a duration such as 90m, 12h or 2d") from None
    if minutes < 1:
        raise argparse.ArgumentTypeError("give at least a minute")
    return minutes


def _price(text: str) -> str:
    """A $/h price as typed, `$0.07` included; Krater parses it, we only reject what is plainly not a price."""
    cleaned = text.strip().lstrip("$").strip()
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a price in dollars per hour, such as 0.12") from None
    if not value.is_finite():  # Decimal reads "nan" and "inf"
        raise argparse.ArgumentTypeError(f"{text!r} isn't a price in dollars per hour, such as 0.12")
    return cleaned


def _spend(text: str) -> int:
    """A spend cap in dollars, `$25` included, as whole cents."""
    cleaned = text.strip().lstrip("$").strip()
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        value = Decimal("nan")
    if not value.is_finite() or value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} isn't an amount in dollars, such as 25")
    return max(1, int((value * 100).to_integral_value()))


def _positive(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a number") from None
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("must be above zero")
    return value


ALLOW_KEYS_HELP = "upload files even if one holds a private key (a test key, say): the whole team can download them"


def _add_job_options(parser: argparse.ArgumentParser) -> None:
    """The options that describe a job, shared by `submit` (which queues it) and `run` (which runs it here)."""
    parser.add_argument(
        "project", nargs="?", help="its id, the first characters of it, or part of its title (or `project` in -f)"
    )
    parser.add_argument(
        "-f", "--file", metavar="JOB.TOML", help="read the options from a TOML file; options given here win"
    )
    parser.add_argument("--name", help="required, here or in the file")
    parser.add_argument("--image", help="your container image; it needs a POSIX sh (required, unless --code)")
    parser.add_argument(
        "--definition",
        type=int,
        metavar="VERSION",
        help="instead of an image: an approved, built version of the project's definition file "
        "(krater definitions list), on a provider that runs Apptainer",
    )
    parser.add_argument(
        "--sif",
        metavar="NAME",
        help="instead of an image: a SIF file that the project's team uploaded, by its name or id (krater sifs list), "
        "on a provider that runs Apptainer",
    )
    parser.add_argument(
        "--code",
        metavar="FOLDER",
        help="run the command inside this folder of code, uploaded as a project input: no image to build. The image "
        f"defaults to {code_mod.DEFAULT_IMAGE}; a requirements.txt is installed first",
    )
    parser.add_argument("--command", dest="job_command", help="what the job runs (not for a box)")
    parser.add_argument(
        "--machines",
        type=int,
        metavar="N",
        help="run the command on this many machines at the same time, connected to each other, on a provider that has "
        "this (default 1)",
    )
    parser.add_argument(
        "--command-for",
        nargs=2,
        action="append",
        default=[],
        metavar=("NUMBER", "COMMAND"),
        help="with --machines: what one of them runs instead of --command, by its number from 1 (repeatable)",
    )
    parser.add_argument("--box", action="store_true", help="an interactive SSH box instead of a job")
    parser.add_argument("--gpu", action="append", default=[], help="a GPU model you accept (repeatable)")
    parser.add_argument("--min-vram", type=int, help="or: any GPU with at least this many GB")
    parser.add_argument(
        "--gpus",
        type=int,
        help="GPUs on the machine (default 1); with --machines at least this many, "
        "since the job gets all GPUs of each machine",
    )
    parser.add_argument(
        "--cpu-only",
        action="store_true",
        help="a machine with no GPU, on a provider that has them (with --cores; not with --gpu, --min-vram or --gpus)",
    )
    parser.add_argument("--cores", type=int, help="CPU cores: required with --cpu-only, else a minimum")
    parser.add_argument("--memory", type=int, metavar="GB", help="at least this much memory, GB")
    parser.add_argument("--disk", type=int, help="GB (default 32)")
    # Not `required=True`: without a price Krater shows what an hour costs now, which is what a member needs to pick.
    parser.add_argument(
        "--limit",
        type=_price,
        help="a limit order, $/h: start at or under it, never pay more, and keep the machine when outbid",
    )
    parser.add_argument("--target", type=_price, help="or: start at or under this, $/h (with --max)")
    parser.add_argument("--max", type=_price, help="never pay more than this, $/h")
    parser.add_argument("--on-demand", action="store_true", help="rent on demand instead of bidding")
    parser.add_argument(
        "--expires",
        type=_duration,
        metavar="DURATION",
        help="cancel it if it hasn't started within this long (90m, 12h, 2d)",
    )
    parser.add_argument(
        "--max-wait", type=_duration, metavar="DURATION", help="how long to wait for the target price (default 12h)"
    )
    parser.add_argument("--on-max-wait", choices=ESCALATIONS, help="then what (default keep_waiting)")
    parser.add_argument(
        "--on-outbid",
        choices=OUTBID,
        help="when outbid for a while: move to another machine, or hold this one (default: hold with --limit)",
    )
    parser.add_argument(
        "--max-runtime",
        type=_duration,
        metavar="DURATION",
        help="stop it after running this long, its files saved by then: 90m, 8h, 2d, or minutes (default 8h)",
    )
    parser.add_argument(
        "--provider",
        metavar="NAME",
        help="where it runs, when the project may use more than one provider (the job form lists them; e.g. vast)",
    )
    parser.add_argument(
        "--max-spend",
        type=_spend,
        metavar="DOLLARS",
        help="stop it once it has cost this much, machine and data together (default: no cap but the budget)",
    )
    parser.add_argument(
        "--data-in", type=int, help="GB the job moves into its machine (image, datasets); Vast bills it per GB"
    )
    parser.add_argument("--data-out", type=int, help="GB the job moves out of its machine (checkpoints, outputs)")
    parser.add_argument(
        "--checkpoint-upload",
        type=int,
        metavar="MINUTES",
        help="upload the changed files in $KRATER_CHECKPOINT_DIR every this many minutes (1 to 60; default 10). "
        "More often loses less work when the job moves machines; each upload is billed as data out",
    )
    parser.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="NAME",
        help="a file from the project's inputs to copy into $KRATER_INPUT_DIR first; a folder ends in / (repeatable). "
        "A finished job's files too: job:ID/outputs/ or job:ID/checkpoints/, found there in jobs/ID/",
    )
    parser.add_argument(
        "--checkpoints-from",
        metavar="JOB",
        help="start from the stored checkpoints of this finished job of the project (its id, or the first 8 characters "
        "or more of it): they are in $KRATER_CHECKPOINT_DIR, and KRATER_RESUMED is 1",
    )
    parser.add_argument(
        "--model",
        metavar="NAME",
        help="a model your command loads from $KRATER_MODEL_DIR: a public one on Hugging Face, such as Qwen/Qwen3-8B "
        "(some of its files: owner/name:a.gguf,b.gguf), or a folder of the project's inputs ending in /. Krater downloads it before the command starts, and machines keep it",
    )
    parser.add_argument(
        "--split-model",
        action="store_true",
        help="with --model and --machines: give each machine only its own layers, for programs that split the model over "
        "the machines",
    )
    parser.add_argument("--count", type=int, help="queue this many copies, each with $KRATER_SWEEP_INDEX (0, 1, ...)")
    parser.add_argument(
        "--sweep",
        action="append",
        default=[],
        metavar="NAME=V1,V2",
        help="one job per value, with $NAME set in its command (repeatable: every combination)",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="krater", description="Krater Compute from a terminal.")
    parser.add_argument("--version", action="version", version=f"krater {__version__}")
    parser.add_argument("--json", action="store_true", help="print Krater's answer as JSON (full ids)")
    commands = parser.add_subparsers(dest="command", required=True)

    login = commands.add_parser("login", help="sign in with Weave")
    login.add_argument(
        "--url",
        default=os.environ.get("KRATER_URL") or DEFAULT_URL,
        help=f"Krater's address (or $KRATER_URL; default {DEFAULT_URL})",
    )
    login.add_argument("--no-browser", action="store_true", help="don't open a browser; paste the code instead")
    commands.add_parser("logout", help="forget the stored sign-in")
    init = commands.add_parser(
        "init", help="write a starter job into a folder: a small training job that checkpoints, resumes and saves"
    )
    init.add_argument("folder", nargs="?", default="krater-starter", help="where (default krater-starter)")
    init.add_argument("--project", help="your project, written into its job.toml")
    init.add_argument("--force", action="store_true", help="replace the starter's files if the folder has them")
    commands.add_parser("whoami", help="who you're signed in as")
    projects = commands.add_parser("projects", help="your projects")
    projects.add_argument("--all", action="store_true", help="include withdrawn and completed projects")

    project_help = "its id, the first characters of it, or part of its title"
    jobs = commands.add_parser("jobs", help="a project's jobs and boxes, newest first")
    jobs.add_argument(
        "--active", action="store_true", help="only those that wait, run or are stopped, not the finished"
    )
    jobs.add_argument("-n", "--limit", type=_positive, metavar="N", help="only the newest N")
    jobs.add_argument("project", help=project_help)

    submit = commands.add_parser("submit", help="queue a job or a box (or a sweep of jobs)")
    submit.set_defaults(submit_parser=submit)
    _add_job_options(submit)
    submit.add_argument("--allow-private-keys", action="store_true", help=ALLOW_KEYS_HELP)
    submit.add_argument(
        "--confirm-transfer-cost",
        action="store_true",
        help="queue it even if its data transfer could cost a large share of the budget, without asking",
    )
    submit.add_argument(
        "--estimate",
        action="store_true",
        help="only say what it may cost and what this shape cost in the last day; queue nothing",
    )
    submit.add_argument(
        "--smoke",
        action="store_true",
        help="a smoke test: run it for a few minutes on the machine it asks for, with KRATER_SMOKE=1 set, "
        "then stop; it passes if the command hasn't failed by then (a sweep tries its first job only)",
    )
    submit.add_argument(
        "--smoke-minutes",
        type=int,
        metavar="N",
        help=f"how long the smoke test runs the command (default {DEFAULT_SMOKE_MINUTES}, at most 30)",
    )
    submit.add_argument(
        "--follow",
        action="store_true",
        help="then print its output until it's finished, and download its outputs here if it succeeded "
        "(exit code like krater wait)",
    )
    submit_workspace = submit.add_mutually_exclusive_group()
    submit_workspace.add_argument(
        "--workspace",
        metavar="WORKSPACE",
        help="a box: continue this saved /workspace (its name, or its id's first 8+ characters; "
        "`krater workspaces list` shows them) instead of starting an empty one",
    )
    submit_workspace.add_argument(
        "--new-workspace", metavar="NAME", help="a box: name its new, empty workspace (default: the box's name)"
    )
    submit.add_argument(
        "--end-holder",
        action="store_true",
        help="with --workspace: if a stopped box uses that workspace, end it (its machine goes) so this box can continue it",
    )

    run_local = commands.add_parser(
        "run",
        help="run a job on this computer in Docker, set up as on Krater: free, to catch mistakes before renting",
    )
    run_local.set_defaults(submit_parser=run_local)
    _add_job_options(run_local)
    run_local.add_argument("--local", action="store_true", help=argparse.SUPPRESS)  # `krater run --local` reads well
    run_local.add_argument(
        "--smoke",
        action="store_true",
        help=f"set KRATER_SMOKE=1 and stop the command after --smoke-minutes (default {DEFAULT_SMOKE_MINUTES})",
    )
    run_local.add_argument("--smoke-minutes", type=int, metavar="N", help="how long a --smoke run lasts")
    run_local.add_argument(
        "--input-dir",
        metavar="FOLDER",
        help="a folder on this computer to give the job as $KRATER_INPUT_DIR (read-only), in place of the "
        "project's inputs",
    )
    run_local.add_argument(
        "--dir",
        metavar="FOLDER",
        help="where the job's outputs/ and checkpoints/ go (default krater-local/<name>)",
    )
    run_local.add_argument("--index", type=int, default=0, help="which job of a sweep to run (default 0, the first)")
    run_local.add_argument(
        "--resumed", action="store_true", help="set KRATER_RESUMED=1, to try the resume path with checkpoints there"
    )
    run_local.add_argument(
        "--local-gpu",
        action="store_true",
        help="give the container this computer's NVIDIA GPUs (needs the NVIDIA container toolkit)",
    )
    run_local.add_argument(
        "--docker", default="docker", help="the container command to use (default docker; or podman)"
    )
    job_help = "its id, the first characters of it, or its name"
    rerun = commands.add_parser("rerun", help="queue a job again with the same settings")
    rerun.add_argument("job", help=job_help)
    rerun.add_argument("--name", help="a new name (default: the same)")
    rerun.add_argument("--confirm-transfer-cost", action="store_true", help="don't ask about a costly transfer")
    rerun.add_argument("--estimate", action="store_true", help="only say what it may cost; queue nothing")
    rerun_smoke = rerun.add_mutually_exclusive_group()
    rerun_smoke.add_argument("--no-smoke", action="store_true", help="after a smoke test passed: queue the full run")
    rerun_smoke.add_argument(
        "--smoke", action="store_true", help=f"run it as a smoke test ({DEFAULT_SMOKE_MINUTES} minutes)"
    )
    show = commands.add_parser("show", help="a job's state, machine and recent events")
    show.add_argument("job", help=job_help)
    machine_help = "of a job on several machines, the one with this number (default 1)"
    logs = commands.add_parser("logs", help="what a job's command printed (the end of it)")
    logs.add_argument("job", help=job_help)
    logs.add_argument("--machine", type=_number_or_all, metavar="N", help=f"{machine_help}, or all: each one's end")
    logs.add_argument("--attempt", type=int, help="an earlier attempt's output (default: the latest)")
    logs.add_argument(
        "--bytes",
        type=int,
        help="how much of the end to show (default 65536, or 4096 of each with --machine all; at most 1 MB)",
    )
    logs.add_argument("-f", "--follow", action="store_true", help="keep printing new output until the job is finished")
    logs.add_argument("--raw", action="store_true", help="print the output as it is, control characters included")
    logs.add_argument("--interval", type=_positive, default=5, help="seconds between checks with --follow (default 5)")
    wait = commands.add_parser("wait", help="wait until a job is finished; exit code 0 if it succeeded")
    wait.add_argument("job", help=job_help)
    wait.add_argument("--timeout", type=_positive, help="give up after this many minutes (exit code 124)")
    wait.add_argument("--interval", type=_positive, default=5, help="seconds between checks (default 5)")
    compare = commands.add_parser("compare", help="jobs' outputs/metrics.json side by side, with cost and runtime")
    compare.add_argument("jobs", nargs="*", metavar="job", help=job_help)
    compare.add_argument(
        "--sweep",
        metavar="NAME",
        help="every job of a sweep (or --count): the jobs named NAME-0, NAME-1, ... (with --project)",
    )
    compare.add_argument("--project", help="the project the sweep is in")
    reason_help = "for admins, on a job of a team they aren't on: why; the team reads it"
    limits = commands.add_parser("limits", help="change a queued or running job's max runtime or spend cap")
    limits.add_argument("job", help=job_help)
    limits.add_argument("--max-runtime", type=_duration, metavar="DURATION", help="of running: 90m, 8h, 2d, or minutes")
    limits.add_argument(
        "--max-spend", metavar="DOLLARS", help="stop it once it has cost this much; `none` removes the cap"
    )
    copy = commands.add_parser(
        "copy", help="for admins: start a changed copy of a team's queued, failed or cancelled job"
    )
    copy.add_argument("job", help=job_help)
    copy.add_argument("--reason", required=True, help="why; the team reads it")
    copy.add_argument("--machines", type=int, metavar="N", help="on this many machines")
    copy.add_argument("--disk", type=int, metavar="GB", help="of each machine")
    copy.add_argument("--max-runtime", type=_duration, metavar="DURATION", help="of running: 90m, 8h, 2d, or minutes")
    copy.add_argument("--command", dest="job_command", help="another command")
    copy.add_argument(
        "--command-for",
        nargs=2,
        action="append",
        metavar=("NUMBER", "COMMAND"),
        help="what one of the machines runs instead (repeatable). These replace all of the old job's: with '' as the "
        "command, that machine runs what the others do",
    )
    copy.add_argument("--from-checkpoints", action="store_true", help="go on from the ended job's checkpoints")
    copy.add_argument("--yes", action="store_true", help="don't ask before a new start or a costly transfer")
    limits.add_argument("--reason", help=reason_help)
    download = commands.add_parser("download", help="download a job's outputs, checkpoints and logs")
    download.add_argument("job", help=job_help)
    download.add_argument("folder", nargs="?", help="the folder to put them in (default: here)")
    download.add_argument("--machine", type=int, metavar="N", help=machine_help)
    download.add_argument("--to", help=argparse.SUPPRESS)  # the folder, as earlier versions took it
    download.add_argument("--only", choices=("outputs", "checkpoints", "logs"), help="just one kind")
    download.add_argument(
        "--skip-existing",
        action="store_true",
        help="leave alone a local file that has the same size (default: fetch everything again)",
    )
    delete_files = commands.add_parser(
        "delete-files", help="delete a finished job's outputs, checkpoints and logs for good, to free storage"
    )
    delete_files.add_argument("job", help=job_help)
    delete_files.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="only these, as `krater download` lays them out: outputs/model.bin, a folder ending in / "
        "(checkpoints/step-100/), or a pattern in quotes, whose * matches anything ('checkpoints/step-1*/'). Default: all",
    )
    delete_files.add_argument("--machine", type=int, metavar="N", help=machine_help)
    delete_files.add_argument(
        "--only",
        action="append",
        choices=("outputs", "checkpoints", "logs"),
        help="just this kind (give it again for another; default: all three)",
    )
    delete_files.add_argument("--yes", action="store_true", help="don't ask first")
    delete_files.add_argument(
        "--reason",
        help="admins: delete them whatever the rules say (a job still running, a finished project, jobs that read "
        "them), and why, for Krater's audit log",
    )
    for action, text in (
        ("cancel", "cancel a job, or end a box now (its machine is destroyed without a last save of /workspace)"),
        ("end", "end a running box: save /workspace, then destroy its machine (its workspace stays)"),
        ("stop", "stop a box (it saves /workspace first)"),
        ("resume", "start a stopped box again on the same machine"),
        (
            "move",
            "move a running job to another machine after a save, or start a stopped box on another one",
        ),
    ):
        command = commands.add_parser(action, help=text)
        command.add_argument("job", help=job_help)
        command.add_argument("--reason", help=reason_help)
        if action == "move":
            command.add_argument("--wait", action="store_true", help="if no machine is free now, move once one is")
            command.add_argument("--stop", action="store_true", help="stop a move that has begun: the job stays")
            command.add_argument("--machine", metavar="ID", help="which machine (admins only)")
            command.add_argument("--yes", action="store_true", help="don't ask, even if work could be lost")

    ssh = commands.add_parser(
        "ssh",
        help="SSH into a running box, or open a shell in your own running job (extra arguments after -- go to ssh)",
    )
    ssh.add_argument("--machine", type=int, metavar="N", help="of a job on several machines: which one (default 1)")
    ssh.add_argument("--reason", help="for admins, in a team's job: why (the team sees it)")
    ssh.add_argument("job", help=job_help)
    ssh.add_argument("ssh_args", nargs=argparse.REMAINDER)
    open_ = commands.add_parser("open", help="open a job's or a project's page in your browser")
    open_.add_argument(
        "target", help="a job or a project: its id, the first characters of it, a job's name, or part of a title"
    )

    secrets = commands.add_parser("secrets", help="a project's secrets (values can't be read back)")
    secret_commands = secrets.add_subparsers(dest="secrets_command", required=True)
    secrets_list = secret_commands.add_parser("list")
    secrets_list.add_argument("project")
    secrets_set = secret_commands.add_parser("set", help="reads the value from stdin, or asks for it")
    secrets_set.add_argument("project")
    secrets_set.add_argument("name")
    secrets_rm = secret_commands.add_parser("rm")
    secrets_rm.add_argument("project")
    secrets_rm.add_argument("name")

    models = commands.add_parser("models", help="models that Krater fetches from Hugging Face before a job needs them")
    model_commands = models.add_subparsers(dest="models_command", required=True)
    model_commands.add_parser("list", help="which ones, and how far they are").add_argument(
        "project", help=project_help
    )
    for action, text in (
        ("fetch", "have Krater fetch one now, so that your first job with it doesn't wait"),
        ("cancel", "take one off the list; a model that Krater has stays stored"),
    ):
        each = model_commands.add_parser(action, help=text)
        each.add_argument("project", help=project_help)
        each.add_argument("model", metavar="MODEL", help="as in krater submit --model, such as Qwen/Qwen3-8B")

    definitions = commands.add_parser("definitions", help="a project's own Apptainer definition files, for its jobs")
    definition_commands = definitions.add_subparsers(dest="definitions_command", required=True)
    definition_commands.add_parser("list").add_argument("project", help=project_help)
    definitions_submit = definition_commands.add_parser("submit", help="send a file for review, as a new version")
    definitions_submit.add_argument("project", help=project_help)
    definitions_submit.add_argument("file", metavar="FILE.def")
    definitions_submit.add_argument("--note", default="", help="a note for the reviewer")

    sif_files = commands.add_parser("sifs", help="SIF files (Apptainer) that a project's team built, for its jobs")
    sif_commands = sif_files.add_subparsers(dest="sifs_command", required=True)
    sif_commands.add_parser("list").add_argument("project", help=project_help)
    sifs_upload = sif_commands.add_parser("upload", help="send a SIF file, and wait until Krater has checked it")
    sifs_upload.add_argument("project", help=project_help)
    sifs_upload.add_argument("file", metavar="FILE.sif")
    sifs_upload.add_argument("--as", dest="as_name", metavar="NAME", help="call it NAME instead of the file's own name")
    sifs_rm = sif_commands.add_parser("rm", help="delete one that no job uses")
    sifs_rm.add_argument("project", help=project_help)
    sifs_rm.add_argument("sif", metavar="NAME", help="its name or id")
    sifs_rm.add_argument("--reason", help="admins: delete it even while a job uses it, and why")

    inputs = commands.add_parser("inputs", help="a project's inputs: files its jobs can copy in before they start")
    input_commands = inputs.add_subparsers(dest="inputs_command", required=True)
    inputs_list = input_commands.add_parser("list")
    inputs_list.add_argument("project", help=project_help)
    inputs_upload = input_commands.add_parser(
        "upload", help="upload files or folders (a folder keeps its name: data/x.csv); same-size files are skipped"
    )
    inputs_upload.add_argument("project", help=project_help)
    inputs_upload.add_argument("paths", nargs="+", metavar="PATH")
    inputs_upload.add_argument("--as", dest="as_name", metavar="NAME", help="store one file or folder under this name")
    inputs_upload.add_argument(
        "--replace",
        action="store_true",
        help="send every file, also over one there at the same size (a file you changed can keep its size)",
    )
    inputs_upload.add_argument("--allow-private-keys", action="store_true", help=ALLOW_KEYS_HELP)
    inputs_rm = input_commands.add_parser("rm", help="delete an input, or a folder of them (ending in /)")
    inputs_rm.add_argument("project", help=project_help)
    inputs_rm.add_argument("name")

    update = commands.add_parser(
        "update", help="share progress: post an update to the project page and its Slack channel"
    )
    update.add_argument("project", help=project_help)
    update_text = update.add_mutually_exclusive_group(required=True)
    update_text.add_argument("-m", "--message", help="the update, in Markdown")
    update_text.add_argument("-f", "--file", help="read the update from a file (- for standard input)")
    update.add_argument(
        "--link",
        action="append",
        default=[],
        metavar="URL",
        help="work you've published (a dataset, a model), for Patchwork to back up; repeat it for more",
    )
    updates = commands.add_parser("updates", help="a project's progress updates and top-up requests, newest first")
    updates.add_argument("project", help=project_help)

    files = commands.add_parser(
        "files", help="everything a project stores (inputs, workspaces, jobs' files), and its quota"
    )
    files.add_argument("project", help=project_help)
    workspaces = commands.add_parser("workspaces", help="a project's workspaces: each box's saved /workspace")
    workspace_commands = workspaces.add_subparsers(dest="workspaces_command", required=True)
    workspaces_list = workspace_commands.add_parser("list")
    workspaces_list.add_argument("project", help=project_help)
    workspace_help = "its name, or its id's first 8+ characters"
    workspaces_download = workspace_commands.add_parser(
        "download", help="download a saved /workspace with its folders, permissions, times and symlinks"
    )
    workspaces_download.add_argument("project", help=project_help)
    workspaces_download.add_argument("workspace", help=workspace_help)
    workspaces_download.add_argument("folder", nargs="?", help="where to put it (default: a folder named after it)")
    workspaces_download.add_argument(
        "--skip-existing", action="store_true", help="leave alone a local file that has the same size"
    )
    workspaces_rm = workspace_commands.add_parser("rm", help="delete a workspace and its files for good")
    workspaces_rm.add_argument("project", help=project_help)
    workspaces_rm.add_argument("workspace", help=workspace_help)
    workspaces_rm.add_argument("--yes", action="store_true", help="don't ask first")
    workspaces_rm.add_argument(
        "--reason", help="admins: delete it even while a box uses it (the box can't save it any more), and why"
    )

    prices = commands.add_parser("prices", help="what an hour cost at Krater's last hourly price check, per GPU model")
    prices.add_argument("--all", action="store_true", help="include models nobody is offering right now")
    prices.add_argument("--gpu", help="only models whose name contains this (any case)")
    return parser


def _table(rows: list[list[str]], say: Callable[[str], None]) -> None:
    if not rows:
        return
    rows = [[follow.clean(str(cell)).replace("\n", " ") for cell in row] for row in rows]  # names teammates typed
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        say("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())


def _checked_at(prices: list[dict]) -> str:
    """When Krater last checked these prices: it samples Vast hourly, so they aren't live. A job rents the cheapest
    offer that fits it when it starts."""
    times = [p["sampled_at"] for p in prices if p.get("sampled_at")]
    if not times:
        return "At Krater's last hourly price check"
    newest = max(times)
    clock = newest[11:16] if len(newest) >= 16 else newest
    return f"At Krater's hourly price check of {clock} UTC"


def _money(value: str | None) -> str:
    return f"${value}" if value is not None else "-"


#: What each action leaves on a job, to tell after a timeout whether it went through: the states it leads to, and the
#: events it (or what follows it soon after) records, newest first in the job's events.
_ACTION_SIGNS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "cancel": (frozenset({"cancelled"}), frozenset({"cancelled"})),
    "end": (frozenset({"cancelled"}), frozenset({"end_requested", "ended", "cancelled"})),
    "stop": (frozenset({"stopped"}), frozenset({"stop_requested", "synced", "stopped"})),
    "resume": (frozenset({"running"}), frozenset({"resume_requested", "resumed"})),
    "move": (frozenset({"queued", "starting", "running"}), frozenset({"move_requested", "requeued"})),
}


def _took_effect(job: dict, action: str) -> bool:
    """Whether `job` shows that `action` was done: a state it leads to, or its event as the newest one."""
    states, kinds = _ACTION_SIGNS[action]
    events = job.get("events") or []
    return job["state"] in states or (bool(events) and events[0].get("kind") in kinds)


def _per_day(usd_per_hour: str) -> str:
    """An hourly rate as dollars a day, rounded up to the cent."""
    cents = (Decimal(usd_per_hour) * 24 * 100).to_integral_value(rounding=ROUND_CEILING)
    return f"${cents / 100:.2f}"


def _when(iso: str) -> str:
    return iso[:16].replace("T", " ") + " UTC"


def _box_lines(box: dict, ident: str, *, ended: bool = False, workspace: dict | None = None) -> list[str]:
    """What `krater show` says about a box's saved /workspace and, when stopped, its end."""
    kept = (
        f"its workspace {workspace['name']!r} keeps the last save of /workspace "
        f"(`krater workspaces download <project> {workspace['name']}`; continue it with `krater submit --box "
        f"--workspace {workspace['name']}`)"
        if workspace
        else None
    )
    if ended:
        if kept:
            return [f"destroyed: its machine and disk are gone; {kept}"]
        return ["destroyed: its disk and saved /workspace are gone and can't be brought back"]
    lines = []
    if box.get("destroy_at"):
        lines.append(
            f"destroyed at {_when(box['destroy_at'])} unless resumed (`krater resume {ident}`); "
            f"`krater cancel {ident}` ends the disk charge now"
            + (". Its workspace stays" if kept else ". Once destroyed, it can't be brought back")
        )
    saved = box.get("workspace_saved_at")
    stored = (
        f", {box['workspace_files']:,} files ({_size(box['workspace_bytes'] or 0)})"
        if saved and box.get("workspace_files") is not None
        else ""
    )
    lines.append(
        f"/workspace saved {_when(saved) if saved else 'not yet'}{stored}: Krater saves it every "
        f"{box.get('workspace_save_minutes', 10)} minutes while the box runs and before it stops; nothing else on "
        "the machine is saved"
    )
    trouble = box.get("save_trouble")
    if trouble:
        lines.append(
            f"NOT SAVING: the last {trouble['failures']} save(s) of /workspace failed, last at {_when(trouble['at'])}: "
            f"{trouble['error'].rstrip('.')}. Work since the last good save is only on the machine; a full storage quota is the "
            "usual cause (`krater files <project>`)"
        )
    if kept:
        lines.append(kept)
    return lines


def _size(count: int) -> str:
    """A byte count people can read: 512 B, 3.4 KB, 12.0 MB, 1.2 GB."""
    value = float(count)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{count} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _windows_console(fileno: int) -> bool:
    """Whether a Windows file descriptor is a real console. `GetConsoleMode` only works on one."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    return bool(kernel32.GetConsoleMode(msvcrt.get_osfhandle(fileno), ctypes.byref(wintypes.DWORD())))


def _is_windows() -> bool:
    return os.name == "nt"


def _stdin_is_terminal() -> bool:
    """Is someone typing at this? On Windows `isatty()` is also true for NUL (`< /dev/null`), so ask the console."""
    if not sys.stdin.isatty():
        return False
    if not _is_windows():
        return True
    try:
        return _windows_console(sys.stdin.fileno())
    except (OSError, ValueError, AttributeError, ImportError):
        return False


def _read_secret(name: str) -> str:
    if not _stdin_is_terminal():
        return sys.stdin.read().rstrip("\n")
    return getpass.getpass(f"Value for {name} (not shown): ")


# ssh's options that take a value (OpenSSH's usage line): the token after one of these is its value, not the command.
SSH_VALUE_OPTIONS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def ssh_command(host: str, port: int, extra: list[str]) -> list[str]:
    """`ssh` with the box's address, the member's options, then any remote command. ssh takes
    `[options] destination [command]`, so the destination goes after the options and before the first other word:
    `krater ssh box -- -i key nvidia-smi` runs `nvidia-smi` on the box."""
    extra = extra[1:] if extra[:1] == ["--"] else list(extra)
    i = 0
    while i < len(extra) and extra[i].startswith("-") and extra[i] != "--":
        flag = extra[i]
        # `-i key` takes the next word; `-ikey` and `-oName=value` carry it already; `-vA` is only flags.
        if len(flag) == 2 and flag[1] in SSH_VALUE_OPTIONS:
            i += 1
        i += 1
    options, remote = extra[:i], extra[i:]
    if remote[:1] == ["--"]:
        remote = remote[1:]
    return ["ssh", "-p", str(port), *options, f"root@{host}", *remote]


def _job_shell(krater: Krater, job: dict, args: argparse.Namespace, *, say, which, call) -> int:
    """`krater ssh` on a job: a shell in it, for the member who queued it, or an admin with a reason."""
    if "shell" not in job:
        say(f"{job['name']} is a job, and this Krater has no shells in jobs yet; only boxes take SSH.")
        return 1
    machine, reason, extra = shell.own_options(args)
    command = ssh_command(shell.HOST, 0, extra)[3:]  # only for how it splits ssh's options from the command
    at = command.index(f"root@{shell.HOST}")
    options, remote = command[:at], command[at + 1 :]
    shell.command(options, remote, "")  # refuses what can't work before a session is opened
    if which("ssh") is None:
        say("No ssh command found. Install OpenSSH's client, then try again.")
        return 1
    body = {name: value for name, value in (("machine", machine), ("reason", reason)) if value}
    opened = krater.post(f"/jobs/{job['id']}/shell", body)
    return shell.connect(
        opened, name=job["name"], url=krater.creds["url"], options=options, remote=remote, say=say, call=call
    )


def _connect(command: list[str]) -> int:
    """Run ssh in place of the CLI. `execvp` doesn't hand a Windows console over to the new process, so run it."""
    if _is_windows():
        return subprocess.call(command)
    os.execvp(command[0], command)
    return 0  # not reached: execvp replaced this process


def _number_or_all(text: str) -> int:
    return ALL_MACHINES if text == "all" else int(text)


def _of_machine(krater: Krater, job_id: str, number: int | None) -> str:
    """The id that has the log and files of one machine of a job on several."""
    if number is None:
        return job_id
    members = (krater.get(f"/jobs/{job_id}").get("cluster") or {}).get("members", [])
    if not members and number == 1:
        return job_id
    found = next((row["id"] for row in members if row["number"] == number), None)
    if found is None:
        has = f"machines 1 to {len(members)}" if members else "one machine"
        raise KraterError(f"The job has {has}: there is no machine {number}.", status=2)
    return found


def _logs_of_all(krater: Krater, args: argparse.Namespace, out: Callable[..., None], say: Callable[[str], None]) -> int:
    """`logs --machine all`: the end of each machine's output, one after another, each line with its number."""
    if args.follow or args.attempt is not None:
        say("--machine all shows the end of each machine's latest output; leave out --follow and --attempt.")
        return 2
    job_id = resolve.resolve_job(krater, args.job)
    members = (krater.get(f"/jobs/{job_id}").get("cluster") or {}).get("members", [])
    logs = [
        {"machine": row["number"], **krater.get(f"/jobs/{row['id']}/logs?bytes={args.bytes}")}
        for row in members or [{"number": 1, "id": job_id}]
    ]

    def render() -> None:
        width = len(str(logs[-1]["machine"]))
        for log in logs:
            text = log["text"].rstrip("\n")
            if not text:
                text = " ".join(["No output yet.", log.get("preparing") or ""]).rstrip()
            for line in (text if args.raw else follow.clean(text)).split("\n"):
                say(f"[{log['machine']:>{width}}] {line}")

    out({"machines": logs}, render)
    return 0


def _explain_prices(krater: Krater, args: argparse.Namespace, say: Callable[[str], None]) -> None:
    """`submit` without --target and --max: what an hour costs now, and what the two options mean. Krater's price
    table is GPUs only, so a CPU-only job gets just the explanation."""
    if getattr(args, "cpu_only", False):
        say(
            "Give a price in USD per hour for the whole machine (cores, memory and disk), e.g. --limit 0.05, or "
            "--target with --max. `krater submit --estimate` shows what it would cost at most."
        )
        return
    rental = "ondemand" if args.on_demand else "bid"
    prices = [p for p in krater.get("/prices")["prices"] if p["rental"] == rental]
    wanted = [g.lower() for g in args.gpu]
    chosen = [p for p in prices if any(w in p["gpu"].lower() for w in wanted)] if wanted else []
    for name in wanted:
        if not any(name in p["gpu"].lower() for p in prices):
            say(f"No price data for '{name}'.")
    if not wanted:
        chosen = [p for p in prices if p["offers"]]
    chosen.sort(key=_cheapest_first)
    if chosen:
        say(f"{_checked_at(chosen)}, per hour, {RENTAL_WORDS[rental]}:")
        _table(
            [["GPU", "CHEAPEST", "MEDIAN", "OFFERS"]]
            + [
                [p["gpu"], _money(p["min_usd_per_hour"]), _money(p["median_usd_per_hour"]), p["offers"]] for p in chosen
            ],
            say,
        )
    say(
        "Give a limit in USD per hour, e.g. --limit 0.07: it starts at or under it, never pays more, and keeps its "
        "machine when outbid. Or --target (start at or under) with --max (never above)."
    )


def _has_fixed_price(krater: Krater, args: argparse.Namespace) -> bool:
    """Whether the job's provider has one price for every machine, so the job needs none of its own. An older Krater
    doesn't say, and wants a price."""
    try:
        found = krater.get(f"/projects/{resolve.resolve_project(krater, args.project)}/providers")["providers"]
    except KraterError as exc:
        if exc.status == 404:
            return False
        raise
    wanted = (args.provider or "").strip().lower()
    chosen = [each for each in found if each["name"] == wanted] if wanted else found
    return len(chosen) == 1 and chosen[0]["machine_usd_per_hour"] is not None


#: How long `--estimate` waits for Krater's live price check of Vast, and how often it asks.
LIVE_PRICE_WAIT_SECONDS = 30
LIVE_PRICE_POLL_SECONDS = 2


def _live_price(krater: Krater, live: dict | None, *, sleep: Callable[[float], None]) -> dict | None:
    """Krater's live price check for the estimated job (an older Krater sends none): asked for while Krater's worker
    searches Vast, for up to `LIVE_PRICE_WAIT_SECONDS`."""
    if not live:
        return None
    waited = 0
    while live.get("status") == "checking" and live.get("poll") and waited < LIVE_PRICE_WAIT_SECONDS:
        sleep(LIVE_PRICE_POLL_SECONDS)
        waited += LIVE_PRICE_POLL_SECONDS
        live = {**krater.get(live["poll"]), "poll": live["poll"]}
    if live.get("status") == "checking":
        return {**live, "text": "Krater's live check of Vast's prices didn't answer in time; try --estimate again."}
    return live


def _may_have_arrived(exc: Exception) -> bool:
    """Whether a submit that failed with `exc` could still have been queued: Krater got it, or may have, and its
    answer was lost."""
    if isinstance(exc, KraterError):
        return exc.status in (502, 504)
    return not isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)


def _copy(krater: Krater, args: argparse.Namespace, *, say, prompt, out) -> int:
    """`krater copy`: an admin's changed copy of a team's job. Asks before each thing that Krater wants confirmed."""
    body: dict = {"reason": args.reason}
    for field, value in (
        ("machines", args.machines),
        ("disk_gb", args.disk),
        ("max_runtime_minutes", args.max_runtime),
        ("command", args.job_command),
    ):
        if value is not None:
            body[field] = value
    if args.command_for:
        body["machine_commands"] = {number.strip(): text for number, text in args.command_for if text.strip()}
    if args.from_checkpoints:
        body["from_checkpoints"] = True
    if args.yes:
        body["confirm_restart"] = body["confirm_transfer_cost"] = True
    job_id = resolve.resolve_job(krater, args.job)
    while True:
        try:
            copied = krater.post(f"/jobs/{job_id}/copy", body)
            break
        except (KraterError, httpx.HTTPError) as exc:
            if _may_have_arrived(exc):
                raise KraterError(
                    "Krater didn't answer, so the copy may or may not be queued. Look before you try again: "
                    f"krater show {short(job_id)}",
                    status=1,
                ) from exc
            confirm = getattr(exc, "confirm", None)
            if confirm not in ("confirm_restart", "confirm_transfer_cost") or body.get(confirm):
                raise
            say(str(exc))
            try:
                answer = prompt("Queue the copy anyway? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                say("Nothing was changed. --yes queues it without asking.")
                return 1
            body[confirm] = True

    def render() -> None:
        say(f"{copied['summary']} The team is told.")
        _warn_of_fit(copied, say)
        say(f"  krater show {short(copied['id'])}")

    out(copied, render)
    return 0


def _move(krater: Krater, args: argparse.Namespace, job: dict, *, say, prompt, out) -> int:
    """`krater move` of a running job. Asks before a move that could lose work."""
    path = f"/jobs/{job['id']}/{'stay' if args.stop else 'move'}"
    body: dict = {"reason": args.reason} if args.reason else {}
    if not args.stop:
        body.update({"wait": True} if args.wait else {}, **({"machine": args.machine} if args.machine else {}))
        if args.yes:
            body["confirm_loss"] = True
    while True:
        try:
            moved = krater.post(path, body)
            break
        except (KraterError, httpx.HTTPError) as exc:
            if _may_have_arrived(exc):
                raise KraterError(
                    "Krater didn't answer, so it may or may not have heard. Look before you try again: "
                    f"krater show {short(job['id'])}",
                    status=1,
                ) from exc
            if getattr(exc, "confirm", None) != "confirm_loss" or body.get("confirm_loss"):
                raise
            say(str(exc))
            try:
                answer = prompt("Move it anyway? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                say("Nothing was changed. --yes moves it without asking.")
                return 1
            body["confirm_loss"] = True

    def render() -> None:
        if args.stop:
            say(f"{moved['name']}: the move is stopped. The job stays where it is.")
            return
        say(
            f"{moved['name']}: moving. It saves its checkpoints first, and runs on where it is if no machine is free or "
            "the save fails."
        )
        say(f"  krater show {short(moved['id'])}  says how it goes; krater move {short(moved['id'])} --stop  stops it.")

    out(moved, render)
    return 0


def _queue(
    krater: Krater,
    path: str,
    runs: list[tuple[dict, dict]],
    args: argparse.Namespace,
    *,
    say: Callable[[str], None],
    prompt: Callable[[str], str],
    out: Callable[[object, Callable[[], None]], None],
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Queue each job (one, or a sweep's), asking once if Krater says the data transfer could cost a lot. If Krater
    refuses one part-way through a sweep, says which were queued before raising."""
    if args.estimate:
        body = {**runs[0][0], "jobs": len(runs)} if len(runs) > 1 else runs[0][0]
        estimate = krater.post(path + "/estimate", body)
        live = _live_price(krater, estimate.get("live"), sleep=sleep)
        if live is not None:
            estimate["live"] = live

        def say_live() -> None:
            if estimate.get("fit"):
                say(estimate["fit"]["text"])
            if live is not None:
                say(live["text"])

        if len(runs) == 1:
            out(estimate, lambda: (say(estimate["summary"]), say_live()))
        else:
            each = estimate.get("total_up_to_cents", estimate.get("up_to_cents", 0))
            out(
                {**estimate, "jobs": len(runs)},
                lambda: (
                    say(
                        f"{len(runs)} jobs. Each: {estimate['summary']} All of them: up to "
                        f"${each * len(runs) / 100:,.2f}."
                    ),
                    say_live(),
                ),
            )
        return 0
    confirm = bool(args.confirm_transfer_cost)
    queued: list[tuple[dict, dict]] = []

    def submit(body: dict) -> dict:
        try:
            return krater.post(path, {**body, "confirm_transfer_cost": True} if confirm else body)
        except (KraterError, httpx.HTTPError) as exc:
            if isinstance(exc, KraterError) and exc.confirm == "confirm_transfer_cost" and not confirm:
                raise  # only a question
            if queued:
                say(f"Queued {len(queued)} of {len(runs)} jobs before Krater refused {body['name']}:")
                _say_queued(queued, say)
            if _may_have_arrived(exc):
                raise KraterError(
                    f"Krater didn't answer, so {body['name']} may or may not be queued. Before you submit it again, "
                    f"look for it: krater jobs {short(path.split('/')[2])}",
                    status=1,
                ) from exc
            raise

    for body, variables in runs:
        try:
            job = submit(body)
        except KraterError as exc:
            if exc.confirm != "confirm_transfer_cost" or confirm:
                raise
            say(str(exc) + (f" (each of the {len(runs)} jobs)" if len(runs) > 1 else ""))
            try:
                answer = prompt("Queue it anyway? [y/N] " if len(runs) == 1 else "Queue them anyway? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                say("Not queued. --confirm-transfer-cost queues it without asking.")
                return 1
            confirm = True
            job = submit(body)
        if body.get("smoke_minutes") and not job.get("smoke_minutes"):
            # A Krater from before smoke tests ignores the field and would run the whole job: take it back at once.
            krater.post(f"/jobs/{job['id']}/cancel")
            raise KraterError(
                "This Krater doesn't run smoke tests yet, so it queued the full job; it was cancelled before it "
                "started. Try `krater run` to test it on this computer.",
                status=1,
            )
        if body.get("max_spend_cents") and "max_spend_cents" not in job:
            # A Krater from before spend caps ignores the field: the job would run uncapped, so take it back at once.
            krater.post(f"/jobs/{job['id']}/cancel")
            raise KraterError(
                "This Krater doesn't take --max-spend yet, so it queued the job without a spend cap; it was cancelled "
                "before it started. Leave out --max-spend, or set a shorter --max-runtime to limit what it can cost.",
                status=1,
            )
        if body.get("provider") and job.get("provider", "vast") != body["provider"]:
            # A Krater from before providers per job ignores the field and runs it on its one provider.
            krater.post(f"/jobs/{job['id']}/cancel")
            raise KraterError(
                f"This Krater doesn't take --provider yet, so it queued the job on its own provider; it was "
                f"cancelled before it started. Leave out --provider {body['provider']}.",
                status=1,
            )
        if (body.get("machines", 1) != 1 or body.get("machine_commands")) and "machines" not in job:
            # A Krater from before cluster jobs ignores the fields and runs it on one machine.
            krater.post(f"/jobs/{job['id']}/cancel")
            raise KraterError(
                "This Krater doesn't take --machines yet, so it queued the job for one machine; it was cancelled "
                "before it started.",
                status=1,
            )
        if body.get("model") and not job.get("model"):
            # A Krater from before models ignores the field: the job would find no $KRATER_MODEL_DIR.
            krater.post(f"/jobs/{job['id']}/cancel")
            raise KraterError(
                "This Krater doesn't take --model yet, so it queued the job without its model; it was cancelled before "
                "it started.",
                status=1,
            )
        if body.get("checkpoints_from") and not job.get("checkpoints_from"):
            # A Krater from before this ignores the field: the job would start from nothing, and pay for it.
            krater.post(f"/jobs/{job['id']}/cancel")
            raise KraterError(
                "This Krater doesn't take --checkpoints-from yet, so it queued the job without the checkpoints; it was "
                "cancelled before it started.",
                status=1,
            )
        if body.get("checkpoint_upload_minutes") and "checkpoint_upload_minutes" not in job:
            # A Krater from before per-job intervals ignores the field: the job runs, uploading on the default timer.
            say("This Krater doesn't take --checkpoint-upload yet: the job uploads its checkpoints every 10 minutes.")
        queued.append((job, variables))
    args.queued_jobs = [job for job, _ in queued]

    if len(queued) == 1:
        job = queued[0][0]

        def one() -> None:
            on = f" on {job['machines']} machines" if job.get("machines", 1) > 1 else ""
            say(f"Queued {job['kind']} {job['id']}{on}: {job['state_reason'] or job['state']}")
            if on:
                say("The job gets all GPUs of each machine, not only the number it asked for.")
            _warn_of_fit(job, say)
            if job.get("estimate"):
                say(job["estimate"]["summary"])
            if job.get("smoke_minutes"):
                then = (
                    "the same `krater submit` without --smoke queues the whole sweep"
                    if getattr(args, "smoke_of_sweep", False)
                    else f"`krater rerun {short(job['id'])} --no-smoke` queues the full run"
                )
                say(
                    f"A smoke test: its command stops after {local.minutes(job['smoke_minutes'])} of running. "
                    f"Once it passes, {then}."
                )

        out(job, one)
    else:

        def many() -> None:
            say(f"Queued {len(queued)} jobs:")
            _say_queued(queued, say)
            _warn_of_fit(queued[0][0], say)
            if queued[0][0].get("estimate"):
                say("Each: " + queued[0][0]["estimate"]["summary"])

        out({"jobs": [job for job, _ in queued]}, many)
    return 0


def _warn_of_fit(job: dict, say: Callable[[str], None]) -> None:
    """Say so when too few machines can run the job that was queued. An older Krater doesn't know."""
    fit = job.get("fit")
    if fit and not fit["can_start"]:
        say(f"Warning: too few machines can run it. {fit['text']}")
        say(f"It is queued and waits for more. To take it back: krater cancel {short(job['id'])}")


def _say_queued(queued: list[tuple[dict, dict]], say: Callable[[str], None]) -> None:
    for job, variables in queued:
        shown = " ".join(f"{k}={v}" for k, v in variables.items() if k != jobfile.INDEX_VAR)
        say(f"  {short(job['id'])}  {job.get('name', '')}  {shown}".rstrip())


def _job_price(job: dict, *, long: bool = False) -> str:
    """A job's price rule: `limit $0.0800` for a limit order, else `$0.0700/$0.1000` (target/max)."""
    if job.get("limit_order"):
        text = f"limit {_money(job['max_usd_per_hour'])}"
        return f"{text}/h (a limit order: keeps its machine when outbid)" if long else text
    if job["target_usd_per_hour"] == job["max_usd_per_hour"]:  # one price: a provider's fixed one
        one, machines = _money(job["max_usd_per_hour"]), job.get("machines", 1)
        if machines == 1:
            return f"{one}/h" if long else one
        # The provider's price is for one machine; the job pays for all of them.
        together = _money(f"{Decimal(job['max_usd_per_hour']) * machines:.4f}")
        return f"{one}/h for each of its {machines} machines ({together}/h together)" if long else together
    if long:
        held = "; keeps its machine when outbid" if job.get("on_outbid") == "hold" else ""
        return f"target {_money(job['target_usd_per_hour'])}/h, max {_money(job['max_usd_per_hour'])}/h{held}"
    return f"{_money(job['target_usd_per_hour'])}/{_money(job['max_usd_per_hour'])}"


def _cpu_only_conflict(args: argparse.Namespace) -> str | None:
    """Why `--cpu-only` can't go with the GPU options given (before `_fill_defaults`, so `--gpus` is only ever the
    member's own), or `None`."""
    if not getattr(args, "cpu_only", False):
        return None
    given = [
        option
        for option, value in (("--gpu", args.gpu), ("--min-vram", args.min_vram), ("--gpus", args.gpus))
        if value not in (None, [])
    ]
    if given:
        return f"--cpu-only is a machine with no GPU: leave out {', '.join(given)}."
    if args.cores is None:
        return "--cpu-only needs --cores: how many CPU cores the job needs."
    return None


def _fill_defaults(args: argparse.Namespace) -> None:
    for dest, default in SUBMIT_DEFAULTS.items():
        if getattr(args, dest) is None:
            setattr(args, dest, default)


def _smoke_minutes(args: argparse.Namespace) -> int | None:
    """The smoke test's minutes: `--smoke` (or `--smoke-minutes` alone) asks for one; None for the full run."""
    if args.smoke_minutes is not None:
        return args.smoke_minutes
    return DEFAULT_SMOKE_MINUTES if args.smoke else None


def _landing(name: str) -> str:
    """Where an input is in $KRATER_INPUT_DIR: another job's files, `job:ID/outputs/`, are in `jobs/ID/outputs`."""
    return (f"jobs/{name.removeprefix('job:')}" if name.startswith("job:") else name).rstrip("/")


def _job_body(args: argparse.Namespace, prices: dict) -> dict:
    """What `krater submit` posts for the options given (after `_fill_defaults`); `krater run` reads the same."""
    body = {
        "name": args.name,
        "image": args.image,
        "command": args.job_command,
        "kind": "box" if args.box else "job",
        "gpu_names": args.gpu,
        "min_gpu_ram_gb": args.min_vram,
        # `--gpus` defaults to 1 (`SUBMIT_DEFAULTS`), so CPU only says 0 itself.
        "num_gpus": 0 if getattr(args, "cpu_only", False) else args.gpus,
        "disk_gb": args.disk,
        **prices,
        "interruptible": not args.on_demand,
        "max_wait_minutes": args.max_wait,
        "on_max_wait": args.on_max_wait,
        "max_runtime_minutes": args.max_runtime,
    }
    if getattr(args, "definition", None) is not None:
        # No image at all: a Krater from before definition files then refuses the job instead of running something else.
        body.pop("image", None)
        body["definition"] = args.definition
    if getattr(args, "sif", None) is not None:
        body.pop("image", None)
        body["sif"] = args.sif
    if args.expires is not None:
        body["max_wait_minutes"], body["on_max_wait"] = args.expires, "cancel"
    if args.on_outbid is not None:
        body["on_outbid"] = args.on_outbid
    if getattr(args, "cores", None) is not None:
        body["cpu_cores"] = args.cores
    if getattr(args, "memory", None) is not None:
        body["memory_gb"] = args.memory
    if args.data_in is not None:
        body["data_in_gb"] = args.data_in
    if args.data_out is not None:
        body["data_out_gb"] = args.data_out
    if getattr(args, "checkpoint_upload", None) is not None:
        body["checkpoint_upload_minutes"] = args.checkpoint_upload
    if getattr(args, "max_spend", None) is not None:
        body["max_spend_cents"] = args.max_spend
    if getattr(args, "provider", None):
        body["provider"] = args.provider.strip().lower()
    if args.input:
        body["inputs"] = args.input
    if getattr(args, "checkpoints_from", None):
        body["checkpoints_from"] = args.checkpoints_from
    if getattr(args, "model", None):
        body["model"] = args.model
        if getattr(args, "split_model", False):
            body["split_model"] = True
    elif getattr(args, "split_model", False):
        raise KraterError("--split-model needs --model: the model to give each machine its layers of.", status=2)
    if (getattr(args, "machines", None) or 1) != 1:
        body["machines"] = args.machines
    if getattr(args, "command_for", None):
        body["machine_commands"] = {number.strip(): command for number, command in args.command_for}
    return body


def _apply_code(args: argparse.Namespace, from_command_line: str | None) -> code_mod.Code | None:
    """`--code`: read the folder, and make the job run in it (on the default image unless one is given). A folder
    named in a job file is relative to the file. Raises `code_mod.CodeError`."""
    if args.definition is not None and (args.image or args.code or args.box):
        raise code_mod.CodeError("--definition replaces --image and --code, and is for jobs, not boxes.")
    if args.sif is not None and (args.image or args.code or args.box or args.definition is not None):
        raise code_mod.CodeError("--sif replaces --image, --code and --definition, and is for jobs, not boxes.")
    if not args.code:
        return None
    if args.box:
        raise code_mod.CodeError("--code is for jobs; a box keeps its own /workspace.")
    if not args.job_command:
        raise code_mod.CodeError("Give --command too: what to run inside the folder, such as python train.py.")
    folder = args.code
    if from_command_line is None and args.file and not os.path.isabs(folder):
        folder = os.path.join(os.path.dirname(os.path.abspath(args.file)), folder)
    found = code_mod.collect(folder)
    args.image = args.image or code_mod.DEFAULT_IMAGE
    builds = found.builds_cuda()
    if builds and "devel" not in args.image.rsplit("/", 1)[-1]:
        args.code_warning = (
            f"This code builds CUDA code on the machine ({', '.join(builds[:3])}), which needs the CUDA toolkit, and "
            f"{args.image} looks like it has none. Use a -devel image (such as "
            f"{code_mod.DEFAULT_IMAGE.replace('-runtime', '-devel')}) with --image, or a prebuilt wheel."
        )
    args.job_command = found.command(args.job_command)
    if getattr(args, "command_for", None):  # an empty one stays empty, and is refused
        args.command_for = [(n, found.command(text) if text.strip() else text) for n, text in args.command_for]
    args.input = [*args.input, found.input_name]
    return found


def _upload_code(
    krater: Krater, http: httpx.Client, project_id: str, found: code_mod.Code, say, *, allow_keys: bool = False
) -> None:
    """Send the folder as the project input `code/<hash>/`, skipping what's already there (an unchanged folder)."""
    base = f"/projects/{project_id}/inputs"
    stored = {f["name"]: f["size_bytes"] for f in krater.get(base)["inputs"]}
    prefix = found.input_name
    files = [(path, prefix + rel) for path, rel in found.files]
    new = [(path, name) for path, name in files if stored.get(name) != os.path.getsize(path)]
    if not new:
        say(f"Code: {found.folder} ({code_mod.describe(found)}) is already on Krater as {prefix}")
        return
    if not allow_keys:
        private_keys.refuse([(path, name.removeprefix(prefix)) for path, name in new])
    for path, name in new:
        _send_input(krater, http, base, path, name, os.path.getsize(path))
    say(f"Code: uploaded {found.folder} ({code_mod.describe(found)}) as the input {prefix}")


def _init(args: argparse.Namespace, say: Callable[[str], None]) -> int:
    try:
        written = init_mod.write(args.folder, project=args.project, force=args.force)
    except init_mod.InitError as exc:
        say(str(exc))
        return 2
    say(f"Wrote {len(written)} files to {args.folder}: {', '.join(written)}.")
    if not args.project:
        say("Set `project` in job.toml to your project's name (or give --project next time).")
    say("Next:")
    say(f"  cd {args.folder}")
    say("  krater run -f job.toml --smoke       # try it here in Docker, free")
    say("  krater submit -f job.toml --estimate # what it may cost on a GPU")
    say("  krater submit -f job.toml            # run it")
    say("README.md says how to make it your own.")
    return 0


def _project_env_names(http: httpx.Client, project: str, say: Callable[[str], None]) -> list[str]:
    """The project's secret names, for `krater run`; empty, with a line saying why, when Krater can't be asked."""
    try:
        krater = Krater(http)
        data = krater.get(f"/projects/{resolve.resolve_project(krater, project)}/secrets")
    except auth.AuthError:
        why = "you're not signed in (krater login)"
    except httpx.HTTPError as exc:
        why = _unreachable(exc)
    except (ResolveError, KraterError) as exc:
        why = str(exc)
    else:
        return [s["name"] for s in data["secrets"]]
    say(f"Running without the project's secrets: couldn't read their names, as {why.rstrip('.')}.")
    say("A job that needs one reads it from your environment here: set it before krater run.")
    return []


def _run_here(
    args: argparse.Namespace,
    http: httpx.Client,
    say: Callable[[str], None],
    execute: Callable[[local.LocalRun], local.Outcome],
    which: Callable[[str], str | None],
) -> int:
    """`krater run`: the job in Docker on this computer (`krater_cli.local`)."""
    code_given = args.code
    try:
        sweep_table = jobfile.apply(jobfile.load(args.file), args, args.submit_parser) if args.file else {}
    except jobfile.JobFileError as exc:
        say(str(exc))
        return 2
    if (conflict := _cpu_only_conflict(args)) is not None:
        say(conflict)
        return 2
    _fill_defaults(args)
    try:
        found = _apply_code(args, code_given)
    except code_mod.CodeError as exc:
        say(str(exc))
        return 2
    if args.box:
        say(
            "A box is an SSH machine with no command to run. To try its image here: "
            f"docker run -it --rm --entrypoint sh {args.image or '<image>'}"
        )
        return 2
    if args.definition is not None:
        say("krater run uses Docker, which can't run a definition file. Build it here with apptainer build.")
        return 2
    if args.sif is not None:
        say("krater run uses Docker, which can't run a SIF. Run it here with apptainer exec.")
        return 2
    missing = [
        option for option, dest in (("--image", "image"), ("--command", "job_command")) if not getattr(args, dest)
    ]
    if missing:
        say(f"Give {', '.join(missing)}, here or in a job file (-f).")
        return 2
    smoke = _smoke_minutes(args)
    if smoke is not None and smoke < 1:
        say("Give --smoke-minutes of 1 or more.")
        return 2
    args.name = args.name or "job"
    try:
        runs = jobfile.expand(_job_body(args, {}), jobfile.sweep_values(args.sweep, sweep_table), args.count)
    except jobfile.JobFileError as exc:
        say(str(exc))
        return 2
    if not 0 <= args.index < len(runs):
        say(f"--index {args.index}: the sweep has jobs 0 to {len(runs) - 1}.")
        return 2
    body, variables = runs[args.index]
    if len(runs) > 1:
        shown = " ".join(f"{k}={v}" for k, v in variables.items() if k != jobfile.INDEX_VAR)
        say(f"Running job {args.index} of the sweep's {len(runs)} ({shown}); --index picks another.")
    if which(args.docker) is None:
        say(
            f"No {args.docker} command found. Install Docker Desktop (docker.com), start it, and try again; "
            "or give --docker podman."
        )
        return 1
    project_inputs = [name for name in args.input if not (found and name == found.input_name)]
    if project_inputs and not args.input_dir:
        say(
            "The job takes project inputs (" + ", ".join(project_inputs) + "). Here, give a folder holding them with "
            "--input-dir FOLDER: the job sees it as $KRATER_INPUT_DIR."
        )
        return 2
    if args.input_dir:
        if not os.path.isdir(args.input_dir):
            say(f"No folder {args.input_dir}.")
            return 2
        absent = [name for name in project_inputs if not os.path.exists(os.path.join(args.input_dir, _landing(name)))]
        if absent:
            say(
                f"Not in {args.input_dir}, so the job won't find them: {', '.join(absent)}. The folder stands for "
                "all of the project's inputs: an input data/x.csv is read from "
                f"{os.path.join(args.input_dir, 'data', 'x.csv')}."
            )
    if "checkpoints_from" in body:
        say(
            "--checkpoints-from is for Krater's own machines. Here, download that job's checkpoints with `krater "
            "download` into the checkpoints folder, and give --resumed."
        )
    if "model" in body:
        say(
            f"Krater brings {body['model']} to its own machines only: here $KRATER_MODEL_DIR isn't set. Let your command "
            "fall back to a folder or a name of yours."
        )
    if found and (left_out := found.left_out()) is not None:
        say(left_out)
    names = _project_env_names(http, args.project, say) if args.project else []
    passed = [name for name in names if name in os.environ]
    unset = len(names) - len(passed)
    if unset:
        # A count, not the names: code scanning treats anything from the secrets list as a secret.
        say(
            f"{unset} of the project's {len(names)} secrets {'is' if unset == 1 else 'are'} not set in this shell, "
            "so the job won't have them (Krater can't send their values here). Set them under the same names; "
            f"`krater secrets list {args.project}` lists them."
        )
    folder = args.dir or os.path.join("krater-local", re.sub(r"[^A-Za-z0-9_.-]+", "-", body["name"]).strip("-."))
    checkpoints = os.path.join(folder, "checkpoints")
    if not args.resumed and local.files_in(checkpoints)[0]:
        say(
            f"{checkpoints} has files from an earlier run, which a first attempt on Krater wouldn't have. "
            "--resumed tries the resume path with them; delete them for a fresh start."
        )
    if "machines" in body:
        say(f"Running it here as one machine, not {body['machines']}: the variables that connect machines aren't set.")
    if args.gpus and not args.local_gpu and not args.cpu_only:
        say("Running without a GPU (--local-gpu gives it this computer's NVIDIA GPUs).")
    run_spec = local.LocalRun(
        image=body["image"],
        command=body["command"],
        name=body["name"],
        folder=folder,
        docker=args.docker,
        input_dir=args.input_dir,
        gpu=args.local_gpu,
        resumed=args.resumed,
        smoke_minutes=smoke,
        env_names=passed,
        mounts=[(found.folder, local.INPUT_DIR + "/" + found.input_name.rstrip("/"))] if found else [],
    )
    say(
        f"Running {body['image']} here, as a Krater machine would"
        + (f", stopped after {local.minutes(smoke)} (smoke test)" if smoke else "")
        + f". Outputs and checkpoints go to {os.path.abspath(folder)}."
    )
    sys.stdout.flush()  # these lines first: the container writes to the same terminal
    outcome = execute(run_spec)
    files, size = local.files_in(os.path.join(folder, "outputs"))
    saved = f" It wrote {files} output file{'s' if files != 1 else ''} ({_size(size)})." if files else ""
    if outcome.interrupted:
        say("Stopped." + saved)
        return INTERRUPTED
    if outcome.smoke_passed:
        say(f"Smoke test passed: the command ran {local.minutes(smoke)} without failing.{saved}")
        return 0
    if outcome.code == 0:
        say(f"Finished: exit code 0.{saved}")
        return 0
    say(f"Failed: exit code {outcome.code}.{saved}")
    hint = local.explain(outcome.code)
    if hint:
        say(hint)
    return outcome.code


def _cheapest_first(price: dict) -> tuple[Decimal, str]:
    cheapest = price["min_usd_per_hour"]
    return (Decimal(cheapest) if cheapest is not None else Decimal("Infinity"), price["gpu"])


def run(
    argv: Sequence[str],
    *,
    http: httpx.Client,
    say: Callable[[str], None] = print,
    prompt: Callable[[str], str] = input,
    read_secret: Callable[[str], str] = _read_secret,
    exec_ssh: Callable[[list[str]], int | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    open_url: Callable[[str], object] = webbrowser.open,
    run_local: Callable[[local.LocalRun], local.Outcome] = local.execute,
    which: Callable[[str], str | None] = shutil.which,
    call_ssh: Callable[..., int] = subprocess.call,
) -> int:
    args = _parser().parse_args(list(argv))

    if args.command == "login":
        if not args.url:
            say("Give Krater's address: krater login --url https://<your Krater>")
            return 2
        creds = auth.login(args.url, http=http, open_browser=not args.no_browser, prompt=prompt, say=say)
        me = Krater(http, sleep=sleep).get("/me")
        say(f"Signed in to {creds['url']} as {me['name']}.")
        return 0
    if args.command == "logout":
        creds = store.load()
        revoked = auth.revoke(creds, http=http) if creds else True  # best effort; the file goes either way
        say("Signed out." if store.clear() else "Not signed in.")
        if not revoked:
            say("Couldn't tell Weave to revoke your tokens; they stay valid there until they expire.")
        return 0

    if args.command == "run":
        return _run_here(args, http, say, run_local, which)  # works without signing in
    if args.command == "init":
        return _init(args, say)  # so does this

    krater = Krater(http, sleep=sleep)

    def out(data: dict, render: Callable[[], None]) -> None:
        if args.json:
            say(json.dumps(data, indent=2))
        else:
            render()

    if args.command == "whoami":
        me = krater.get("/me")
        roles = [role for role in ("member", "reviewer", "admin") if me.get(role)]
        out(me, lambda: say(f"{me['name']} <{me['email']}> ({', '.join(roles)}) on {krater.creds['url']}"))
    elif args.command == "projects":
        data = krater.get("/projects")
        shown = [p for p in data["projects"] if args.all or p["status"] not in FINISHED_PROJECTS]
        hidden = len(data["projects"]) - len(shown)
        rows = [["ID", "STATUS", "TITLE"]] + [
            [short(p["id"]), p["status"] + ("" if p["can_launch"] else " (can't launch)"), p["title"] or "Untitled"]
            for p in shown
        ]

        def render_projects() -> None:
            if shown:
                _table(rows, say)
            elif not data["projects"]:
                say("You're not on any project's team.")
            if hidden:
                say(f"({hidden} finished project{'s' if hidden != 1 else ''} hidden; --all shows them)")

        out(data, render_projects)
    elif args.command == "jobs":
        data = krater.get(f"/projects/{resolve.resolve_project(krater, args.project)}/jobs")
        if args.active:
            data["jobs"] = [j for j in data["jobs"] if j["state"] not in follow.FINISHED_STATES]
        if args.limit is not None:
            data["jobs"] = data["jobs"][: int(args.limit)]
        rows = [["ID", "KIND", "STATE", "PRICE", "SPENT", "NAME"]] + [
            [
                short(j["id"]),
                j["kind"],
                j["state"] + (" (smoke test)" if j.get("smoke_minutes") else "") + _unsaved_mark(j),
                _job_price(j),
                f"${j['spend_cents'] / 100:.2f}",
                j["name"],
            ]
            for j in data["jobs"]
        ]
        out(
            data,
            lambda: _table(rows, say) if data["jobs"] else say("No active jobs." if args.active else "No jobs yet."),
        )
    elif args.command == "submit":
        code_given = args.code
        try:
            sweep_table = jobfile.apply(jobfile.load(args.file), args, args.submit_parser) if args.file else {}
        except jobfile.JobFileError as exc:
            say(str(exc))
            return 2
        if (conflict := _cpu_only_conflict(args)) is not None:
            say(conflict)
            return 2
        _fill_defaults(args)
        try:
            found = _apply_code(args, code_given)
        except code_mod.CodeError as exc:
            say(str(exc))
            return 2
        smoke = _smoke_minutes(args)
        if smoke is not None and args.box:
            say("A smoke test is for jobs: a box already runs until you stop it.")
            return 2
        missing = [
            option
            for option, dest in (("a project", "project"), ("--name", "name"), ("--image", "image"))
            if not getattr(args, dest) and not (dest == "image" and (args.definition or args.sif))
        ]
        if missing:
            say(f"Give {', '.join(missing)}, here or in a job file (-f).")
            return 2
        if args.limit is not None and (args.target is not None or args.max is not None):
            say("Give --limit, or --target with --max, not both.")
            return 2
        if args.limit is None and args.target is None and args.max is None and _has_fixed_price(krater, args):
            prices = {}
        elif args.limit is None and (args.target is None or args.max is None):
            _explain_prices(krater, args, say)
            return 2
        else:
            prices = (
                {"limit_usd_per_hour": args.limit}
                if args.limit is not None
                else {"target_usd_per_hour": args.target, "max_usd_per_hour": args.max}
            )
        body = _job_body(args, prices)
        if (args.workspace or args.new_workspace or args.end_holder) and not args.box:
            say("--workspace, --new-workspace and --end-holder are for a box (--box).")
            return 2
        if args.end_holder and not args.workspace:
            say("--end-holder goes with --workspace.")
            return 2
        if args.workspace:
            body["workspace"] = args.workspace
            if args.end_holder:
                body["end_holder"] = True
        elif args.new_workspace:
            body["workspace_name"] = args.new_workspace
        if smoke is not None:
            # Only this: everything else stays the full run's, so `rerun --no-smoke` queues exactly that.
            body["smoke_minutes"] = smoke
        try:
            runs = jobfile.expand(body, jobfile.sweep_values(args.sweep, sweep_table), args.count)
        except jobfile.JobFileError as exc:
            say(str(exc))
            return 2
        if args.follow and (args.box or args.estimate or args.json or len(runs) > 1):
            say("--follow is for one job: not a box, a sweep, --estimate or --json.")
            return 2
        if smoke is not None and len(runs) > 1:
            # A smoke test checks that the job starts and runs; one of the sweep's jobs shows that for all of them.
            say(f"A smoke test runs only the first of the sweep's {len(runs)} jobs ({runs[0][0]['name']}).")
            runs = runs[:1]
            args.smoke_of_sweep = True
        project_id = resolve.resolve_project(krater, args.project)
        if getattr(args, "code_warning", None):
            say(args.code_warning)
        if found is not None:
            if (left_out := found.left_out()) is not None:
                say(left_out)
            try:
                _upload_code(krater, http, project_id, found, say, allow_keys=args.allow_private_keys)
            except private_keys.PrivateKeyFound as exc:
                say(str(exc))
                return 2
        path = f"/projects/{project_id}/jobs"
        queued = _queue(krater, path, runs, args, say=say, prompt=prompt, out=out, sleep=sleep)
        if queued != 0 or not args.follow:
            return queued
        return _follow_then_download(krater, http, args.queued_jobs[0]["id"], args, say, sleep)
    elif args.command == "rerun":
        source = krater.get(f"/jobs/{resolve.resolve_job(krater, args.job)}")
        if not source.get("spec"):
            say("This Krater doesn't send a job's settings yet, so it can't be run again from here.")
            return 1
        body = {**source["spec"], **({"name": args.name} if args.name else {})}
        if args.no_smoke:
            body.pop("smoke_minutes", None)  # the full run: the job kept its own max runtime
        elif args.smoke:
            if body.get("kind") == "box":
                say("A smoke test is for jobs: a box already runs until you stop it.")
                return 2
            body["smoke_minutes"] = DEFAULT_SMOKE_MINUTES
        return _queue(
            krater,
            f"/projects/{source['project_id']}/jobs",
            [(body, {})],
            args,
            say=say,
            prompt=prompt,
            out=out,
            sleep=sleep,
        )
    elif args.command == "show":
        job = krater.get(f"/jobs/{resolve.resolve_job(krater, args.job)}")
        printed = say

        def render() -> None:
            def say(text: str) -> None:
                printed(follow.clean(text))  # its name, image and events hold what a teammate or the job wrote

            say(
                f"{job['name']} ({job['kind']}): {job['state']}"
                + (f" - {job['state_reason']}" if job["state_reason"] else "")
            )
            if job.get("fit"):  # it waits for its model or image
                say(f"  {job['fit']['text']}")
            if job.get("unsaved"):  # its reason, above, says what
                say(f"  {_unsaved_help(job)}")
            say(f"  image {job['image']}; {_job_price(job, long=True)}")
            smoke = job.get("smoke_minutes")
            if smoke:
                say(
                    f"  smoke test: the command is stopped after {local.minutes(smoke)} of running"
                    + (
                        f"; `krater rerun {resolve.short(job['id'])} --no-smoke` queues the full run"
                        if job["state"] == "succeeded"
                        else ""
                    )
                )
            if job["kind"] == "job" and job.get("checkpoint_upload_minutes_effective"):
                every = job["checkpoint_upload_minutes_effective"]
                say(
                    f"  checkpoints: changed files upload every {local.minutes(every)}"
                    + ("" if job.get("checkpoint_upload_minutes") else " (the default)")
                )
            say(
                f"  spent ${job['spend_cents'] / 100:.2f}"
                + (f"; exit code {job['exit_code']}" if job["exit_code"] is not None else "")
            )
            costs = job.get("costs") or []
            shown = [f"{part['label'].lower()} ${_best(part) / 1_000_000:.3f}" for part in costs if _best(part)]
            if shown:
                say("  cost: " + ", ".join(shown))
            machine = job.get("machine")
            if machine:
                now_rate = machine.get("usd_per_hour_now")  # absent from a Krater before it
                if machine["state"] == "stopped" and now_rate is not None:
                    say(
                        f"  machine: {machine['gpu']}, stopped: {_money(now_rate)}/h while stopped, only its disk "
                        f"(about {_per_day(now_rate)} a day); {_money(machine['usd_per_hour'])}/h running"
                    )
                else:
                    say(f"  machine: {machine['gpu']} at {_money(machine['usd_per_hour'])}/h, {machine['state']}")
                # Only while it runs: a stopped box keeps its old address, which no longer answers.
                if machine.get("ssh_host") and job["kind"] == "box" and job["state"] == "running":
                    say(
                        f"  ssh: krater ssh {resolve.short(job['id'])}  "
                        f"(ssh -p {machine['ssh_port']} root@{machine['ssh_host']})"
                    )
            if (job.get("shell") or {}).get("ready"):
                say(f"  shell: krater ssh {resolve.short(job['id'])}")
            for row in (job.get("cluster") or {}).get("members", []):
                here = " (above)" if row["id"] == job["id"] else ""
                ended = f", exit code {row['exit_code']}" if row["exit_code"] is not None else ""
                lacks = f". {row['unsaved']['message']}" if row.get("unsaved") else ""
                say(f"  machine {row['number']}{here}: {row['state']}{ended}{lacks}")
            if job.get("cluster"):
                say(f"  one machine's output: krater logs {resolve.short(job['id'])} --machine 2")
            box = job.get("box")
            if box:
                lines = _box_lines(
                    box, short(job["id"]), ended=job["state"] in follow.FINISHED_STATES, workspace=job.get("workspace")
                )
                for line in lines:
                    say(f"  {line}")
            for event in job.get("events", [])[:10]:
                say(f"  {event['at'][:19].replace('T', ' ')}  {event['message']}")

        out(job, render)
    elif args.command == "logs":
        if args.bytes is None:
            args.bytes = 4096 if args.machine == ALL_MACHINES else 65536
        if args.machine == ALL_MACHINES:
            return _logs_of_all(krater, args, out, say)
        job_id = _of_machine(krater, resolve.resolve_job(krater, args.job), args.machine)
        if args.follow:
            if args.attempt is not None or args.json:
                say("--follow shows the latest attempt as text; leave out --attempt and --json.")
                return 2
            try:
                follow.follow_logs(
                    krater, job_id, tail_bytes=args.bytes, interval=args.interval, say=say, sleep=sleep, raw=args.raw
                )
            except KeyboardInterrupt:
                return INTERRUPTED
            return 0
        query = f"?bytes={args.bytes}" + (f"&attempt={args.attempt}" if args.attempt is not None else "")
        data = krater.get(f"/jobs/{job_id}/logs{query}")

        def render_logs() -> None:
            latest = data.get("latest_attempt")
            if args.attempt is None and latest and data["attempt"] is not None and latest > data["attempt"]:
                say(f"[attempt {latest} has no output yet; showing attempt {data['attempt']}]")
                if data.get("preparing"):
                    say(f"[{data['preparing']}]")
            if not data["text"]:
                say(" ".join(["No output yet.", data.get("preparing") or ""]).rstrip())
                return
            if data["truncated"]:
                say(f"[the last part of attempt {data['attempt']}'s output; krater download {args.job} --only logs]")
            say(data["text"].rstrip("\n") if args.raw else follow.clean(data["text"].rstrip("\n")))

        out(data, render_logs)
    elif args.command == "wait":
        job_id = resolve.resolve_job(krater, args.job)
        try:
            job, finished = follow.wait(
                krater,
                job_id,
                interval=args.interval,
                timeout_minutes=args.timeout,
                say=say,
                sleep=sleep,
                clock=clock,
                quiet=args.json,
            )
        except KeyboardInterrupt:
            return INTERRUPTED
        if not finished:
            minutes = f"{args.timeout:g} minute" + ("" if args.timeout == 1 else "s")
            say(f"Gave up after {minutes}; {job['name']} is still {job['state']}.")
            return TIMED_OUT
        out(job, lambda: None)
        return follow.exit_code_for(job)
    elif args.command == "download":
        job_id = _of_machine(krater, resolve.resolve_job(krater, args.job), args.machine)
        return _download(krater, http, job_id, args, say)
    elif args.command == "delete-files":
        job_id = _of_machine(krater, resolve.resolve_job(krater, args.job), args.machine)
        return _delete_files(krater, job_id, args, say, out, prompt)
    elif args.command == "compare":
        refs = list(args.jobs)
        if args.sweep:
            if not args.project:
                say("Give --project with --sweep: the project the sweep is in.")
                return 2
            project_id = resolve.resolve_project(krater, args.project)
            listed = krater.get(f"/projects/{project_id}/jobs")["jobs"]
            pattern = re.compile(rf"^{re.escape(args.sweep)}-\d+$")
            found = [j["id"] for j in reversed(listed) if pattern.match(str(j.get("name", "")))]
            if not found:
                say(f"No jobs named {args.sweep}-0, {args.sweep}-1, ... in that project.")
                return 1
            refs += found
        if not refs:
            say("Give the jobs to compare, or --sweep NAME --project PROJECT.")
            return 2
        return _compare(krater, http, refs, say, out)
    elif args.command == "limits":
        if args.max_runtime is None and args.max_spend is None:
            say("Give --max-runtime, --max-spend, or both.")
            return 2
        body: dict = {}
        if args.max_runtime is not None:
            body["max_runtime_minutes"] = args.max_runtime
        if args.max_spend is not None:
            if args.max_spend.strip().lower() in ("none", "off", "0"):
                body["max_spend_cents"] = None
            else:
                try:
                    body["max_spend_cents"] = _spend(args.max_spend)
                except argparse.ArgumentTypeError as exc:
                    say(str(exc))
                    return 2
        if args.reason:
            body["reason"] = args.reason
        job_id = resolve.resolve_job(krater, args.job)
        changed = krater.post(f"/jobs/{job_id}/limits", body)
        out(
            changed,
            lambda: say(
                ("Changed: " + "; ".join(changed["changed"]) + ".") if changed.get("changed") else "Nothing to change."
            ),
        )
    elif args.command == "copy":
        return _copy(krater, args, say=say, prompt=prompt, out=out)
    elif args.command in ("cancel", "end", "stop", "resume", "move"):
        job_id = resolve.resolve_job(krater, args.job)
        if args.command == "move":
            job = krater.get(f"/jobs/{job_id}")
            if job["kind"] != "box":
                return _move(krater, args, job, say=say, prompt=prompt, out=out)
            if args.stop or args.wait or args.machine:
                say("--stop, --wait and --machine are for a running job, not for a box.")
                return 2
        try:
            job = krater.post(f"/jobs/{job_id}/{args.command}", {"reason": args.reason} if args.reason else None)
        except httpx.TimeoutException:
            # Krater may have done it and only been slow to answer (a slow Weave check of who you are, say). Asking
            # again could act twice, so look at the job instead of guessing.
            job = krater.get(f"/jobs/{job_id}")
            if not _took_effect(job, args.command):
                say(
                    f"Krater didn't answer in time, and {job['name']} ({job['state']}) shows no sign of the "
                    f"{args.command}. Try again."
                )
                return 1
            say(f"Krater was slow to answer, but the {args.command} went through.")

        def acted() -> None:
            if args.command == "stop" and job["state"] == "running":
                # A box stops once its workspace is saved: say that, not "running".
                say(
                    f"{job['name']}: stopping. Its /workspace is saved first, then the machine stops "
                    f"(`krater show {resolve.short(job['id'])}` says when)."
                )
            elif args.command == "end" and job["state"] == "running":
                say(
                    f"{job['name']}: ending. Its /workspace is saved first, then the machine is destroyed; "
                    f"its workspace stays (`krater show {resolve.short(job['id'])}` says when)."
                )
            else:
                say(f"{job['name']}: {job['state']}" + (f" - {job['state_reason']}" if job["state_reason"] else ""))
                if args.command in ("cancel", "end") and job["kind"] == "box":
                    workspace = job.get("workspace")
                    say(
                        f"  Its machine is destroyed; its workspace {workspace['name']!r} keeps the last save."
                        if workspace
                        else "  Its machine is destroyed with its disk and saved /workspace, without a last save; "
                        "it can't be brought back."
                    )

        out(job, acted)
    elif args.command == "ssh":
        job = krater.get(f"/jobs/{resolve.resolve_job(krater, args.job)}")
        machine = job.get("machine") or {}
        if job["kind"] != "box":
            try:
                return _job_shell(krater, job, args, say=say, which=which, call=call_ssh)
            except shell.ShellError as exc:
                say(str(exc))
                return 2
        if job["state"] != "running":
            # A machine can have an address long before the box is up (starting) or after it is gone (stopped).
            yet = " yet" if job["state"] in ("queued", "starting") else ""
            say(f"{job['name']} isn't running{yet} ({job['state']}). Try `krater show {job['id']}`.")
            return 1
        if not machine.get("ssh_host"):
            say(f"{job['name']} has no SSH address yet. Try `krater show {job['id']}`.")
            return 1
        command = ssh_command(machine["ssh_host"], machine["ssh_port"], args.ssh_args)
        if exec_ssh is not None:
            return exec_ssh(command) or 0
        if shutil.which("ssh") is None:
            say("No ssh command found. Run: " + " ".join(command))
            return 1
        return _connect(command)
    elif args.command == "open":
        kind, item = resolve.resolve_job_or_project(krater, args.target)
        base = krater.creds["url"].rstrip("/")
        page = (
            f"{base}/projects/{item['project_id']}/compute/{item['id']}"
            if kind == "job"
            else f"{base}/projects/{item['id']}"
        )
        say(page)
        open_url(page)
    elif args.command == "secrets":
        base = f"/projects/{resolve.resolve_project(krater, args.project)}/secrets"
        if args.secrets_command == "list":
            data = krater.get(base)
            rows = [["NAME", "UPDATED"]] + [
                [s["name"], s["updated_at"][:16].replace("T", " ")] for s in data["secrets"]
            ]
            out(data, lambda: _table(rows, say) if data["secrets"] else say("No secrets."))
        elif args.secrets_command == "set":
            value = read_secret(args.name)
            if not value:
                say("No value given; nothing changed.")
                return 1
            data = krater.put(f"{base}/{args.name}", {"value": value})
            out(data, lambda: say(f"Saved {data['name']}. Jobs get it when they next start."))
        else:
            data = krater.delete(f"{base}/{args.name}")
            out(data, lambda: say(f"Deleted {args.name}."))
    elif args.command == "models":
        base = f"/projects/{resolve.resolve_project(krater, args.project)}/models"
        if args.models_command == "fetch":
            data = krater.post(base, {"model": args.model})
            if data["state"] == "ready":
                told = f"Krater has {data['name']} already ({_size(data['total_bytes'])})."
            else:
                told = (
                    f"Krater fetches {data['name']} ({_size(data['total_bytes'])}). "
                    f"See how far it is: krater models list {args.project}"
                )
            out(data, lambda: say(told))
        elif args.models_command == "cancel":
            found = [m for m in krater.get(base)["models"] if args.model in (m["name"], m["id"])]
            if not found:
                raise ResolveError(f"The project's list has no model {args.model!r}. krater models list shows it.")
            for each in found:  # the same name twice: two versions of the model
                data = krater.delete(f"{base}/{each['id']}")
            out(data, lambda: say(f"{found[0]['name']} is off the list."))
        else:
            _show_models(krater.get(base), out, say)
    elif args.command == "definitions":
        base = f"/projects/{resolve.resolve_project(krater, args.project)}/definitions"
        if args.definitions_command == "submit":
            try:
                with open(args.file, encoding="utf-8", newline="") as handle:
                    content = handle.read()
            except (OSError, UnicodeDecodeError) as exc:
                raise ResolveError(f"Couldn't read {args.file} as text: {exc}") from None
            data = krater.post(base, json={"content": content, "note": args.note})
            out(data, lambda: say(f"Submitted version {data['version']} for review: {data['url']}"))
        else:
            data = krater.get(base)
            rows = [["VERSION", "STATE", "BUILT", "SUBMITTED"]] + [
                [
                    str(d["version"]),
                    d["state"],
                    "yes" if d["built"] else "building" if d["building"] else "no",
                    d["submitted_at"][:16].replace("T", " "),
                ]
                for d in data["definitions"]
            ]
            out(data, lambda: _table(rows, say) if data["definitions"] else say("No definition files yet."))
    elif args.command == "sifs":
        base = f"/projects/{resolve.resolve_project(krater, args.project)}/sifs"
        if args.sifs_command == "upload":
            data = _upload_sif(
                krater,
                http,
                base,
                args.file,
                args.as_name,
                say=lambda text: None if args.json else say(text),
                sleep=sleep,
            )
            out(data, lambda: say(f"{data['name']} is ready: krater submit ... --sif {data['name']}"))
        elif args.sifs_command == "rm":
            found = _find_sif(krater.get(base)["sifs"], args.sif)
            query = f"?{urlencode({'reason': args.reason})}" if args.reason else ""
            data = krater.delete(f"{base}/{found['id']}{query}")
            out(data, lambda: say(f"Deleted {found['name']}."))
        else:
            data = krater.get(base)
            _show_sifs(data, out, say)
    elif args.command == "inputs":
        project_id = resolve.resolve_project(krater, args.project)
        base = f"/projects/{project_id}/inputs"
        if args.inputs_command == "list":
            data = krater.get(base)
            rows = [["NAME", "SIZE"]] + [[f["name"], _size(f["size_bytes"])] for f in data["inputs"]]
            out(data, lambda: _table(rows, say) if data["inputs"] else say("No inputs yet."))
        elif args.inputs_command == "upload":
            try:
                return _upload_inputs(
                    krater,
                    http,
                    base,
                    args.paths,
                    args.as_name,
                    say,
                    replace=args.replace,
                    allow_keys=args.allow_private_keys,
                )
            except private_keys.PrivateKeyFound as exc:
                say(str(exc))
                return 2
        else:
            data = krater.delete(f"{base}/{quote(args.name, safe='/')}")
            count = data["deleted"]
            out(data, lambda: say(f"Deleted {count} input file{'s' if count != 1 else ''}."))
    elif args.command == "update":
        if args.file is not None:
            if args.file == "-":
                text = sys.stdin.read()
            else:
                with open(args.file, encoding="utf-8-sig", errors="replace") as handle:  # Notepad may write a BOM
                    text = handle.read()
        else:
            text = args.message
        project_id = resolve.resolve_project(krater, args.project)
        data = krater.post(
            f"/projects/{project_id}/updates", json={"body": text} | ({"links": args.link} if args.link else {})
        )
        out(data, lambda: say(f"Posted. It's on the project page ({data['url']}) and in the project's Slack channel."))
    elif args.command == "updates":
        data = krater.get(f"/projects/{resolve.resolve_project(krater, args.project)}/updates")
        out(data, lambda: _say_updates(data, say))
    elif args.command == "files":
        data = krater.get(f"/projects/{resolve.resolve_project(krater, args.project)}/files")
        out(data, lambda: _say_files(data, say))
    elif args.command == "workspaces":
        project_id = resolve.resolve_project(krater, args.project)
        base = f"/projects/{project_id}/workspaces"
        if args.workspaces_command == "list":
            data = krater.get(base)
            rows = [["ID", "NAME", "LAST SAVED", "SIZE", "IN USE BY"]] + [
                [
                    short(w["id"]),
                    w["name"],
                    _when(w["last_saved_at"]) if w["last_saved_at"] else "never",
                    _size(w["bytes"]) if w["bytes"] is not None else "-",
                    f"{w['holder']['name']} ({w['holder']['state']})" if w["holder"] else "-",
                ]
                for w in data["workspaces"]
            ]
            out(data, lambda: _table(rows, say) if data["workspaces"] else say("No workspaces yet."))
            return 0
        workspace = _find_workspace(krater.get(base)["workspaces"], args.workspace)
        if args.workspaces_command == "download":
            return _download_workspace(krater, http, f"{base}/{workspace['id']}/files", workspace, args, say)
        if workspace["holder"] and not args.reason:
            say(f"The box {workspace['holder']['name']} uses {workspace['name']}. End it first.")
            return 1
        if not args.yes and prompt(
            f"Delete the workspace {workspace['name']} and its files for good? [y/N] "
        ).strip().lower() not in ("y", "yes"):
            say("Nothing deleted.")
            return 1
        query = f"?{urlencode({'reason': args.reason})}" if args.reason else ""
        data = krater.delete(f"{base}/{workspace['id']}{query}")
        out(data, lambda: say(f"Deleted {workspace['name']} ({data['deleted']:,} stored files)."))
    elif args.command == "prices":
        data = krater.get("/prices")
        rows = [p for p in data["prices"] if not args.gpu or args.gpu.lower() in p["gpu"].lower()]
        listed = sorted((p for p in rows if args.all or p["offers"]), key=_cheapest_first)

        def render_prices() -> None:
            if listed:
                say(f"{_checked_at(listed)}, per hour:")
                _table(
                    [["GPU", "RENTAL", "CHEAPEST", "MEDIAN", "OFFERS"]]
                    + [
                        [
                            p["gpu"],
                            RENTAL_WORDS.get(p["rental"], p["rental"]),
                            _money(p["min_usd_per_hour"]),
                            _money(p["median_usd_per_hour"]),
                            p["offers"],
                        ]
                        for p in listed
                    ],
                    say,
                )
            elif rows:
                say("Nobody is offering those right now (--all lists them anyway).")
            elif args.gpu:
                say(f"No GPU model matches '{args.gpu}'.")
            else:
                say("No prices yet.")

        out(data, render_prices)
    return 0


AREAS = ("outputs", "checkpoints", "logs", "workspace")


def _say_updates(data: dict, say: Callable[[str], None]) -> None:
    if not data["updates"]:
        say("No updates yet. Post one with `krater update PROJECT -m TEXT`.")
    for update in data["updates"]:
        used = f"spent ${update['spent_cents'] / 100:,.2f} of ${update['ceiling_cents'] / 100:,.2f}"
        if update["percent_used"] is not None:
            used += f" ({update['percent_used']}%)"
        say(f"{update['created_at'][:10]}  {update['author']}: {used}")
        if update["topup_cents"] is not None:
            outcome = (update["topup_outcome"] or "pending").replace("_", " ")
            say(f"  top-up: ${update['topup_cents'] / 100:,.2f} more ({outcome}): {update['topup_reason']}")
        for line in update["body"].splitlines():
            say(f"  {line}")
        for link in update.get("links", []):  # a server from before the field sends none
            say(f"  published: {link}")
        say("")
    if data.get("can_post"):
        say(f"Ask for more budget on the web: {data['topup_url']}")


def _names(path: str, pattern: str) -> bool:
    """Whether `pattern` names the stored file `path` (`area/name`): the path itself, a folder of it ending in /, or a
    shell-style pattern, whose * also crosses folders (`checkpoints/step-1*/` takes what is in those folders)."""
    if path == pattern or (pattern.endswith("/") and path.startswith(pattern)):
        return True
    if not any(ch in pattern for ch in "*?["):
        return False
    folders = [path[: i + 1] for i, ch in enumerate(path) if ch == "/"]
    return fnmatch.fnmatchcase(path, pattern) or any(fnmatch.fnmatchcase(f, pattern.rstrip("/") + "/") for f in folders)


def _matching(files: list[dict], pattern: str) -> list[dict]:
    return [f for f in files if _names(f"{f['area']}/{f['name']}", pattern)]


def _delete_files(
    krater: Krater,
    job_id: str,
    args: argparse.Namespace,
    say: Callable[[str], None],
    out: Callable[..., None],
    prompt: Callable[[str], str],
) -> int:
    """`krater delete-files`: say what goes, ask, then delete. Krater refuses while the job runs, or while a job still
    to finish reads any of them."""
    areas = [area for area in ("outputs", "checkpoints", "logs") if not args.only or area in args.only]
    files = [f for f in krater.get(f"/jobs/{job_id}/files")["files"] if f["area"] in areas]
    if args.paths:
        chosen: dict[str, dict] = {}
        for pattern in args.paths:
            hits = _matching(files, pattern)
            if not hits:
                say(
                    f"Job {short(job_id)} has nothing stored at {pattern}. `krater download {short(job_id)}` lays its files out the same way."
                )
                return 2
            chosen.update((f"{f['area']}/{f['name']}", f) for f in hits)
        files = list(chosen.values())
    if not files:
        say(f"Job {short(job_id)} has no {' or '.join(areas)} stored. Nothing deleted.")
        return 0
    counts = []
    for area in areas:
        mine = [f for f in files if f["area"] == area]
        if mine:
            counts.append(f"{len(mine):,} {area} ({_size(sum(f['size_bytes'] for f in mine))})")
    cluster = krater.get(f"/jobs/{job_id}").get("cluster")
    whose = f"job {short(job_id)}"
    if cluster:
        # Each machine of a job on several has files of its own: only this one's go.
        whose = f"machine {cluster['number']} of job {short(job_id)} (the other machines' files stay; --machine N)"
    if args.paths and not args.yes:  # what a pattern took, to read before saying yes
        for f in files[:10]:
            say(f"  {f['area']}/{f['name']} ({_size(f['size_bytes'])})")
        if len(files) > 10:
            say(f"  and {len(files) - 10:,} more")
    if not args.yes and prompt(
        f"Delete {', '.join(counts)} of {whose} for good? Krater keeps no other copy. [y/N] "
    ).strip().lower() not in ("y", "yes"):
        say("Nothing deleted.")
        return 1
    body: dict = {"paths": [f"{f['area']}/{f['name']}" for f in files]} if args.paths else {"areas": areas}
    if args.reason:
        body["reason"] = args.reason
    data = krater.post(f"/jobs/{job_id}/files/delete", body)
    out(
        data,
        lambda: say(
            f"Deleted {data['deleted']:,} stored {'file' if data['deleted'] == 1 else 'files'} ({_size(data['bytes'])})."
        ),
    )
    return 0


def _say_files(data: dict, say: Callable[[str], None]) -> None:
    total, quota = data["total"], data["quota_bytes"]
    share = f" ({100 * total['bytes'] // quota}%)" if quota else ""
    say(f"{_size(total['bytes'])} of {_size(quota)} used{share}, {total['files']:,} files.")
    say(f"inputs: {data['inputs']['files']:,} files, {_size(data['inputs']['bytes'])}")
    if data["workspaces"]:
        say("workspaces:")
        _table(
            [["  ID", "NAME", "LAST SAVED", "SIZE", "IN USE BY"]]
            + [
                [
                    "  " + short(w["id"]),
                    w["name"],
                    _when(w["last_saved_at"]) if w["last_saved_at"] else "never",
                    _size(w["stored"]["bytes"]),
                    w["holder"]["name"] if w["holder"] else "-",
                ]
                for w in data["workspaces"]
            ],
            say,
        )
    if data["jobs"]:
        say("jobs' files:")
        _table(
            [["  ID", "NAME", "OUTPUTS", "CHECKPOINTS", "LOGS"]]
            + [
                ["  " + short(j["id"]), j["name"]]
                + [_size(j["areas"][area]["bytes"]) if area in j["areas"] else "-" for area in AREAS[:3]]
                for j in data["jobs"]
            ],
            say,
        )
    if data.get("images", {}).get("files"):  # an older Krater doesn't send it
        say(f"built images: {data['images']['files']:,} files, {_size(data['images']['bytes'])}")
    if data["other"]["files"]:
        say(f"other: {data['other']['files']:,} files, {_size(data['other']['bytes'])}")


def _find_workspace(listed: list[dict], ref: str) -> dict:
    """A workspace by id, its first 8+ characters, or its exact name."""
    ref = ref.strip()
    for workspace in listed:
        if workspace["id"] == ref:
            return workspace
    by_id = [w for w in listed if len(ref) >= 8 and w["id"].startswith(ref)]
    if len(by_id) == 1:
        return by_id[0]
    by_name = [w for w in listed if w["name"] == ref]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise KraterError(f"More than one workspace is named {ref!r}; give its id.", status=2)
    raise KraterError(f"No workspace {ref!r}; `krater workspaces list` shows them.", status=2)


def _safe_parts(path: str) -> list[str] | None:
    parts = path.split("/")
    if not path or path.startswith("/") or any(part in ("", ".", "..") for part in parts) or "\\" in path:
        return None
    return parts


def _inside(root: str, target: str) -> bool:
    """Whether `target` is under `root` once every symlink on its way is followed, so a symlink the workspace
    restored can't carry a later file out of the folder."""
    real_root, real = os.path.realpath(root), os.path.realpath(target)
    return real == real_root or real.startswith(real_root + os.sep)


def _download_workspace(
    krater: Krater, http: httpx.Client, path: str, workspace: dict, args: argparse.Namespace, say
) -> int:
    """`krater workspaces download`: a saved /workspace as it was. Folders first, then files (each with its mode and
    modification time), then symlinks last, so none can redirect a file. On Windows, where making a symlink needs
    rights most accounts lack, a symlink becomes a small `NAME.symlink` file saying where it pointed."""
    data = krater.get(path)
    entries = data["entries"]
    if not entries:
        say("Nothing saved in this workspace yet.")
        return 0
    root = os.path.abspath(args.folder or re.sub(r"[^\w.-]+", "-", workspace["name"]).strip("-") or workspace["id"])
    os.makedirs(root, exist_ok=True)
    fetched = already = failed = total = 0
    skipped = []
    dirs, files, links = [], [], []
    for entry in entries:
        parts = _safe_parts(entry["path"])
        if parts is None:
            skipped.append(entry["path"])
            continue
        target = os.path.join(root, *parts)
        kinds = {"dir": dirs, "file": files, "link": links}
        if entry["type"] in kinds:
            kinds[entry["type"]].append((entry, target))
    for entry, target in list(dirs):
        if not _inside(root, target):
            dirs.remove((entry, target))
            skipped.append(entry["path"])
            continue
        os.makedirs(target, exist_ok=True)
    for entry, target in files:
        label = entry["path"]
        if not _inside(root, target):
            skipped.append(label)
            continue
        total += entry["size_bytes"]
        try:
            if args.skip_existing and os.path.isfile(target) and os.path.getsize(target) == entry["size_bytes"]:
                already += 1
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            refused = _fetch(http, entry["url"], target)
            if refused is not None and _expired(refused):
                # The URLs last 15 minutes: ask again for all of them.
                fresh = {e["path"]: e for e in krater.get(path)["entries"]}
                for later, _ in files:
                    if later["path"] in fresh:
                        later["url"] = fresh[later["path"]]["url"]
                refused = _fetch(http, entry["url"], target)
            if refused is not None:
                refused.raise_for_status()
            _set_mode_and_time(target, entry)
        except (OSError, httpx.HTTPError) as exc:  # one file's trouble must not cost the others
            say(f"{label}  failed: {_file_trouble(exc)}")
            failed += 1
            continue
        fetched += 1
    noted = 0
    for entry, target in links:
        if os.path.lexists(target):
            continue
        if not _inside(root, os.path.dirname(target)):
            skipped.append(entry["path"])
            continue
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.symlink(entry["target"] or "", target)
        except (OSError, NotImplementedError):
            with open(target + ".symlink", "w", encoding="utf-8") as handle:
                handle.write(f"A symlink to {entry['target']}\n")
            noted += 1
    for entry, target in sorted(dirs, key=lambda d: d[1], reverse=True):
        _set_mode_and_time(target, entry)
    for label in skipped:
        say(f"Skipped {label}: not a plain relative path.")
    saved = f"{fetched} file" + ("" if fetched == 1 else "s")
    extra = (
        (f", {already} already here" if already else "")
        + (f", {failed} failed" if failed else "")
        + (f", {len(links)} symlinks" if links else "")
    )
    say(f"Saved {saved}{extra}: {_size(total)} in all, under {root}.")
    if noted:
        say(f"{noted} symlinks couldn't be made here, so each is a NAME.symlink file saying where it pointed.")
    if not data.get("has_manifest", True):
        say("This workspace was saved before Krater kept its folders, modes and symlinks: only its files came back.")
    return 1 if failed else 0


def _set_mode_and_time(target: str, entry: dict) -> None:
    """Give a restored file or folder its saved permissions (not on Windows) and modification time."""
    mode = int(entry.get("mode") or 0) & 0o7777
    if mode and not _is_windows():
        os.chmod(target, mode)
    mtime = int(entry.get("mtime_ns") or 0)
    if mtime:
        os.utime(target, ns=(mtime, mtime))


def _expired(response: httpx.Response) -> bool:
    """Did the storage refuse a presigned URL because its time ran out? (403, or 400 saying the request expired.)"""
    if response.status_code == 403:
        return True
    return response.status_code == 400 and "expire" in response.text.lower()


def _file_list(krater: Krater, job_id: str, only: str | None) -> list[dict]:
    data = krater.get(f"/jobs/{job_id}/files")
    return [f for f in data["files"] if only is None or f["area"] == only]


def _input_files(paths: list[str], as_name: str | None) -> list[tuple[str, str]]:
    """(local path, stored name) for each file to upload. A folder keeps its own name as the stored folder."""
    if as_name and len(paths) > 1:
        raise KraterError("--as names one file or folder; give one path with it.", status=2)
    found = []
    for path in paths:
        base = (as_name or os.path.basename(os.path.abspath(path))).strip("/")  # `.` by its folder's own name
        if os.path.isdir(path):
            for root, dirs, names in os.walk(path):
                dirs.sort()
                for name in sorted(names):
                    local = os.path.join(root, name)
                    found.append((local, f"{base}/{os.path.relpath(local, path).replace(os.sep, '/')}"))
        elif os.path.isfile(path):
            found.append((path, base))
        else:
            raise KraterError(f"No file or folder {path}.", status=2)
    return found


def _upload_inputs(
    krater: Krater,
    http: httpx.Client,
    base: str,
    paths: list[str],
    as_name: str | None,
    say: Callable[[str], None],
    *,
    replace: bool = False,
    allow_keys: bool = False,
) -> int:
    files = _input_files(paths, as_name)
    stored = {} if replace else {f["name"]: f["size_bytes"] for f in krater.get(base)["inputs"]}
    new = [(path, name) for path, name in files if stored.get(name) != os.path.getsize(path)]
    if not allow_keys:
        private_keys.refuse(new)  # all of them, before the first one goes out
    for path, name in new:
        size = os.path.getsize(path)
        _send_input(krater, http, base, path, name, size)
        say(f"Uploaded {name} ({_size(size)})")
    if skipped := len(files) - len(new):
        say(f"{skipped} already there at the same size, skipped. If you changed one, --replace sends it again.")
    if not files:
        say("No files to upload.")
    return 0


def _send_input(krater: Krater, http: httpx.Client, base: str, path: str, name: str, size: int) -> None:
    upload = krater.post(f"{base}/upload", {"name": name, "size": size})
    with open(path, "rb") as handle:
        if "url" in upload:
            _put(http, upload["url"], handle, 0, size)
        else:
            part = upload["part_bytes"]
            etags = [
                _put(http, url, handle, n * part, min(part, size - n * part)) for n, url in enumerate(upload["parts"])
            ]
            krater.post(f"{base}/complete", {"name": name, "upload_id": upload["upload_id"], "etags": etags})


def _show_models(data: dict, out, say: Callable[[str], None]) -> None:
    def table() -> None:
        if not data["models"]:
            say("No models. krater models fetch <project> <model> has Krater fetch one before a job needs it.")
            return
        rows = [["NAME", "STATE", "SIZE"]]
        for each in data["models"]:
            size = _size(each["total_bytes"])
            if each["state"] in ("waiting", "fetching"):
                size = f"{_size(each['fetched_bytes'])} of {size}"
            rows.append([each["name"], "not stored" if each["state"] == "gone" else each["state"], size])
        _table(rows, say)
        for each in data["models"]:
            if each["note"]:
                say(f"{each['name']}: {each['note']}")

    out(data, table)


def _show_sifs(data: dict, out, say: Callable[[str], None]) -> None:
    def table() -> None:
        if data["off"]:
            say(data["off"])
        if not data["sifs"]:
            say("No uploaded SIFs.")
            return
        rows = [["NAME", "STATE", "SIZE", "UPLOADED", "ID"]]
        for each in data["sifs"]:
            state = "checking" if each["state"] == "uploaded" else each["state"]
            size = _size(each["size_bytes"]) if each["size_bytes"] else ""
            rows.append([each["name"], state, size, each["created_at"][:16].replace("T", " "), each["id"]])
        _table(rows, say)
        for each in data["sifs"]:
            if each["error"]:
                say(f"{each['name']}: {each['error']}")

    out(data, table)


def _find_sif(sifs: list[dict], ref: str) -> dict:
    found = [each for each in sifs if ref in (each["id"], each["name"])]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ResolveError(f"The project has no uploaded SIF {ref!r}. krater sifs list shows them.")
    raise ResolveError(f"{len(found)} uploaded SIFs are called {ref!r}. Give an id: krater sifs list shows them.")


def _upload_sif(
    krater: Krater,
    http: httpx.Client,
    base: str,
    path: str,
    as_name: str | None,
    *,
    say: Callable[[str], None],
    sleep: Callable[[float], None],
) -> dict:
    """Send the file in parts, with the sha256 of what was read, and wait until Krater has checked it. Returns the
    ready upload. One that fails on the way is deleted, so that it doesn't count in the quota, unless Krater has all of
    it or can't be asked."""
    if not (os.path.isfile(path) and os.access(path, os.R_OK)):
        raise ResolveError(f"Couldn't read {path}: it isn't a file that you can read.")
    with open(path, "rb") as handle:
        before = os.fstat(handle.fileno())
        name = as_name or os.path.basename(path)
        begun = krater.post(base, {"name": name, "size": before.st_size})
        url, part, digest, etags = f"{base}/{begun['id']}", begun["part_bytes"], hashlib.sha256(), []
        try:
            for number, address in enumerate(begun["parts"]):
                expected = min(part, before.st_size - number * part)
                content = handle.read(expected)
                now = os.fstat(handle.fileno())
                if len(content) != expected or (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                    raise KraterError(f"{path} changed during the upload. Start again when it is complete.", status=2)
                digest.update(content)
                etags.append(_put_part(http, address, content, sleep=sleep))
                say(f"Uploaded {_size(number * part + expected)} of {_size(before.st_size)}")
            done = {"etags": etags, "sha256": digest.hexdigest()}
            _patiently(lambda: krater.post(f"{url}/complete", done), sleep=sleep)
        except BaseException as exc:
            try:  # Krater itself looks whether it has the whole file: the last call may still run there
                left = _patiently(lambda: krater.delete(f"{url}?unfinished=true"), sleep=sleep)
            except (auth.AuthError, KraterError, httpx.HTTPError):
                print(  # with --json too
                    f"krater: Krater can't say whether it has the whole file, so it keeps upload {begun['id']}. "
                    "krater sifs list shows it, and krater sifs rm deletes it.",
                    file=sys.stderr,
                )
                raise exc from None
            if left["state"] == "deleted" or not isinstance(exc, (KraterError, httpx.HTTPError)):
                raise
            if left["state"] == "failed":
                raise _refused_sif(left) from None
            # Krater has the whole file, and only its answer got lost.
    say("Krater is checking the file. You can stop waiting (Ctrl-C): krater sifs list shows the result.")
    while (data := krater.get(url))["state"] == "uploaded":
        sleep(5)
    if data["state"] != "ready":
        raise _refused_sif(data)
    return data


def _refused_sif(upload: dict) -> KraterError:
    return KraterError(f"Krater refused {upload['name']}: {upload['error']}", status=422)


def _patiently(call: Callable[[], dict], *, sleep: Callable[[float], None], tries: int = 4) -> dict:
    """`call`, again after an outage: only for one that Krater takes twice."""
    for left in reversed(range(tries)):
        try:
            return call()
        except KraterError as exc:
            if exc.status < 500 or not left:
                raise
        except httpx.TransportError:
            if not left:
                raise
        sleep(5 * (tries - left))
    raise AssertionError("unreachable")


def _put_part(http: httpx.Client, url: str, content: bytes, *, sleep: Callable[[float], None], tries: int = 4) -> str:
    """PUT one part to its presigned URL, again after an outage. Returns the ETag storage answers with."""
    for left in reversed(range(tries)):
        try:
            response = http.put(url, content=content, timeout=httpx.Timeout(300, connect=10))
        except httpx.TransportError as exc:
            problem, status = f"Krater's storage can't be reached ({type(exc).__name__})", 503
        else:
            if response.status_code < 300:
                return response.headers.get("ETag", "")
            problem, status = f"Storage refused the upload ({response.status_code})", response.status_code
        if status < 500 or not left:
            break
        sleep(5 * (tries - left))
    raise KraterError(f"{problem}; try again.", status=status)


def _put(http: httpx.Client, url: str, handle, offset: int, length: int) -> str:
    """PUT `length` bytes of `handle` from `offset` to a presigned URL (at most one 64 MB part, so it's read whole).
    Returns the ETag storage answers with."""
    handle.seek(offset)
    piece = handle.read(length)
    response = _storage_patiently(lambda: http.put(url, content=piece, timeout=httpx.Timeout(300, connect=10)))
    if response.status_code == 403:
        raise KraterError(
            "Storage refused the upload (403): an upload has an hour, and this one may have run out. Send it over a "
            "faster connection, or split the file.",
            status=403,
        )
    if response.status_code >= 300:
        raise KraterError(
            f"Storage refused the upload ({response.status_code}); try again.", status=response.status_code
        )
    return response.headers.get("ETag", "")


#: Pauses before each new try when storage, or the connection to it, fails for a moment.
STORAGE_PAUSES = (1.0, 3.0, 8.0)


def _storage_patiently(send: Callable[[], httpx.Response | None]) -> httpx.Response | None:
    """`send`, tried again after `STORAGE_PAUSES` when the connection failed or storage answered 429 or 5xx. Sending
    or fetching the same bytes twice does no harm."""
    for pause in STORAGE_PAUSES:
        try:
            response = send()
        except httpx.TransportError:
            pass
        else:
            if response is None or not (response.status_code == 429 or response.status_code >= 500):
                return response
        time.sleep(pause)
    return send()


def _file_trouble(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPError):
        return _unreachable(exc)
    return getattr(exc, "strerror", None) or str(exc)


def _fetch(http: httpx.Client, url: str, target: str) -> httpx.Response | None:
    """Download `url` into `target` (via a .partial file). Returns the response if it was refused, else None."""
    return _storage_patiently(lambda: _fetch_once(http, url, target))


def _fetch_once(http: httpx.Client, url: str, target: str) -> httpx.Response | None:
    partial = target + ".partial"
    try:
        with http.stream("GET", url) as response:  # a presigned URL: no Krater sign-in goes with it
            if response.status_code >= 400:
                response.read()
                return response
            with open(partial, "wb") as handle:
                handle.writelines(response.iter_bytes())
        os.replace(partial, target)
    finally:
        try:
            os.unlink(partial)
        except OSError:
            pass
    return None


def _unsaved_mark(job: dict) -> str:
    unsaved = job.get("unsaved")
    if not unsaved:
        return ""
    return " (files not saved)" if unsaved["certain"] else " (files may be missing)"


def _unsaved_help(job: dict) -> str:
    name = short(job["id"])
    return (
        f"what Krater has: `krater download {name}`. If it has checkpoints, a new job can go on from them: "
        f"`krater submit --checkpoints-from {name} ...`"
    )


def _unsaved_of(krater: Krater, job_id: str, only: str | None) -> str | None:
    """What Krater says is missing of an ended job's files, unless it is all of another kind than `only`. None from a
    Krater that doesn't say. Never a reason not to download the rest."""
    try:
        unsaved = krater.get(f"/jobs/{job_id}").get("unsaved")
    except (KraterError, httpx.HTTPError):
        return None
    if not unsaved or (only and unsaved["areas"] and only not in unsaved["areas"]):
        return None
    return follow.clean(unsaved["message"])


def _download(krater: Krater, http: httpx.Client, job_id: str, args: argparse.Namespace, say) -> int:
    """`krater download`. Presigned URLs last 15 minutes, so a long download asks for fresh ones when one runs out."""
    files = _file_list(krater, job_id, args.only)
    lacks = _unsaved_of(krater, job_id, args.only)
    if not files:
        say("Nothing to download yet." if lacks is None else f"Nothing to download. {lacks}")
        return 0
    root = os.path.abspath(args.folder or args.to or ".")
    fetched = already = failed = total = 0
    for file in files:
        label = f"{file['area']}/{file['name']}"
        parts = str(file["name"]).split("/")
        if file["area"] not in AREAS or any(part in ("", ".", "..") for part in parts):
            say(f"Skipped {file['name']}: not a plain relative path.")
            continue
        target = os.path.abspath(os.path.join(root, file["area"], *parts))
        if not target.startswith(root + os.sep):
            say(f"Skipped {file['name']}: not a plain relative path.")
            continue
        total += file["size_bytes"]
        try:
            if args.skip_existing and os.path.isfile(target) and os.path.getsize(target) == file["size_bytes"]:
                say(f"{label}  already here")
                already += 1
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            refused = _fetch(http, file["url"], target)
            if refused is not None and _expired(refused):
                # Ask again for the whole list: the URLs of the files still to come have run down too.
                fresh = {(f["area"], f["name"]): f for f in _file_list(krater, job_id, args.only)}
                again = fresh.get((file["area"], file["name"]))
                if again is None:
                    say(f"{label}  is gone from the job; skipped.")
                    failed += 1
                    continue
                for later in files:
                    newer = fresh.get((later["area"], later["name"]))
                    if newer is not None:
                        later["url"] = newer["url"]
                refused = _fetch(http, again["url"], target)
            if refused is not None:
                refused.raise_for_status()
        except (OSError, httpx.HTTPError) as exc:  # one file's trouble must not cost the others
            say(f"{label}  failed: {_file_trouble(exc)}")
            failed += 1
            continue
        say(f"{label}  ({_size(file['size_bytes'])})")
        fetched += 1
    saved = f"{fetched} file" + ("" if fetched == 1 else "s")
    extra = (f", {already} already here" if already else "") + (f", {failed} failed" if failed else "")
    say(f"Saved {saved}{extra}: {_size(total)} in all, under {root}.")
    if lacks is not None:
        say(f"These aren't all of the job's files, or may not be. {lacks}")
    return 1 if failed else 0


def _follow_then_download(
    krater: Krater, http: httpx.Client, job_id: str, args: argparse.Namespace, say, sleep: Callable[[float], None]
) -> int:
    """`krater submit --follow`: the job's output until it's finished, then its outputs here if it succeeded."""
    say(f"Following {short(job_id)}; Ctrl+C stops following (the job keeps running).")
    try:
        job = follow.follow_logs(krater, job_id, tail_bytes=65536, interval=5, say=say, sleep=sleep)
    except KeyboardInterrupt:
        say(f"Stopped following. krater logs -f {short(job_id)} picks it up again.")
        return INTERRUPTED
    if job["state"] == "succeeded":
        _download(
            krater, http, job_id, argparse.Namespace(only="outputs", folder=None, to=None, skip_existing=False), say
        )
    return follow.exit_code_for(job)


def _compare(krater: Krater, http: httpx.Client, refs: list[str], say, out) -> int:
    """`krater compare`: each job's outputs/metrics.json (a JSON object), one column per job."""
    columns: list[tuple[str, dict]] = []
    facts: list[dict] = []
    for ref in refs:
        job_id = resolve.resolve_job(krater, ref)
        job = krater.get(f"/jobs/{job_id}")
        label = f"{job['name']} ({short(job_id)})"
        found = next((f for f in _file_list(krater, job_id, "outputs") if f["name"] == "metrics.json"), None)
        metrics: dict = {}
        if found is None:
            say(f"{label}: no outputs/metrics.json.")
        else:
            try:
                response = http.get(found["url"])
                response.raise_for_status()
                data = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                say(f"{label}: couldn't read its metrics.json ({exc}).")
            else:
                if isinstance(data, dict):
                    metrics = _flat(data)
                else:
                    say(f"{label}: its metrics.json isn't a JSON object.")
        columns.append((label, metrics))
        facts.append(_job_facts(job))
    keys = sorted({key for _, metrics in columns for key in metrics})

    def render() -> None:
        rows = [["", *(label for label, _ in columns)]]
        rows += [[name, *(f[name] for f in facts)] for name in ("state", "cost", "runtime", "gpu")]
        rows += [[key, *(_cell(metrics.get(key)) for _, metrics in columns)] for key in keys]
        _table(rows, say)
        if not keys:
            say("No metrics to compare. A job writes them to $KRATER_OUTPUT_DIR/metrics.json, as a JSON object.")

    out(
        {
            "jobs": [
                {"job": label, **fact, "metrics": metrics}
                for (label, metrics), fact in zip(columns, facts, strict=True)
            ]
        },
        render,
    )
    return 0 if keys else 1


def _job_facts(job: dict) -> dict:
    """What `compare` shows above the metrics: the job's state, what it cost, how long it ran, and its GPU."""
    started, ended = job.get("started_at"), job.get("ended_at")
    runtime = "-"
    if started:
        from datetime import datetime, timezone

        begin = datetime.fromisoformat(started)
        finish = datetime.fromisoformat(ended) if ended else datetime.now(timezone.utc)
        minutes = max(0, int((finish - begin).total_seconds() // 60))
        runtime = f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"
    machine = job.get("machine") or {}
    gpu = machine.get("gpu") or "/".join(job.get("gpu_names") or []) or "-"
    cents = job.get("spend_cents")
    return {
        "state": job.get("state", "-"),
        "cost": "-" if cents is None else f"${cents / 100:,.2f}",
        "runtime": runtime,
        "gpu": gpu,
    }


def _flat(data: dict, prefix: str = "") -> dict:
    """Nested objects as dotted keys (`eval.loss`); lists are shown as they are."""
    flat: dict = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update(_flat(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _cell(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.6g}"
    text = value if isinstance(value, str) else json.dumps(value)
    return follow.clean(text)[:40]


def _unreachable(exc: httpx.HTTPError) -> str:
    try:
        host = exc.request.url.host
    except RuntimeError:  # an error raised without a request attached
        host = None
    where = host or "Krater or Weave"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{where} answered {exc.response.status_code}."
    if isinstance(exc, httpx.TimeoutException):
        return f"{where} didn't answer in time."
    return f"couldn't reach {where} ({exc.__class__.__name__}). Check the address and your connection."


def _best(part: dict) -> int:
    """Vast's charge for a cost part once it has one, else Krater's estimate."""
    return part["charged_microusd"] if part["charged_microusd"] is not None else part["estimate_microusd"]


#: The option behind a field Krater refuses, where the two names differ enough to leave someone looking.
FIELD_OPTIONS = {
    "provider": "--provider",
    "gpu_names": "--gpu",
    "num_gpus": "--gpus",
    "min_gpu_ram_gb": "--min-vram",
    "cpu_cores": "--cores",
    "memory_gb": "--memory",
    "disk_gb": "--disk",
    "limit_usd_per_hour": "--limit",
    "target_usd_per_hour": "--target",
    "max_usd_per_hour": "--max",
    "max_runtime_minutes": "--max-runtime",
    "max_wait_minutes": "--max-wait",
    "max_spend_cents": "--max-spend",
    "smoke_minutes": "--smoke-minutes",
    "checkpoint_upload_minutes": "--checkpoint-upload",
    "data_in_gb": "--data-in",
    "data_out_gb": "--data-out",
    "inputs": "--input",
    "checkpoints_from": "--checkpoints-from",
    "model": "--model",
}


def report(exc: Exception) -> int:
    """Say what went wrong on stderr, in a line a member can act on. Returns the exit code."""
    if isinstance(exc, KraterError):
        print(f"krater: {exc}", file=sys.stderr)
        for field, problem in exc.fields.items():
            print(f"  {FIELD_OPTIONS.get(field, field)}: {problem}", file=sys.stderr)
    elif isinstance(exc, httpx.HTTPError):
        print(f"krater: {_unreachable(exc)}", file=sys.stderr)
    elif isinstance(exc, EOFError):
        print("krater: that needs an answer, and nothing is typing here.", file=sys.stderr)
    elif isinstance(exc, OSError) and exc.filename:
        print(f"krater: {exc.filename}: {exc.strerror or exc}", file=sys.stderr)
    else:  # AuthError, ResolveError
        print(f"krater: {exc}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        # A Windows console or a redirect may not know a character in a title or a log: show "?" rather than crash.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    # A change (stop, cancel, submit) checks you with Weave first, up to four calls of 10 s each when Weave is slow.
    with httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0)) as http:
        try:
            code = run(sys.argv[1:] if argv is None else argv, http=http)
        except (auth.AuthError, ResolveError, KraterError, httpx.HTTPError, OSError, EOFError) as exc:
            code = report(exc)
        except KeyboardInterrupt:
            code = INTERRUPTED
    raise SystemExit(code)


if __name__ == "__main__":
    main()
