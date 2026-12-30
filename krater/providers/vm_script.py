"""Pieces of the shell script that starts a job on a provider that rents whole VMs (Lambda, Azure): each such provider
writes its own script, and these are what must be right in all of them. The environment carries the runner's token, so a
value is only ever in a file, never on a command line."""

from __future__ import annotations

import re
import shlex

from krater.providers.launch import Launch

#: The Docker container's name on the VM.
CONTAINER = "krater-job"
ENV_END = "KRATER_ENV_END"
BOOTSTRAP_END = "KRATER_BOOTSTRAP_END"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def quote(value: str) -> str:
    """A single-quoted sh word: any value, newlines included, read back exactly."""
    return "'" + value.replace("'", "'\\''") + "'"


def check(launch: Launch, title: str) -> None:
    """Refuse a launch that these scripts can't carry."""
    if launch.box:
        raise ValueError(f"{title} machines can't be boxes: they can't be stopped and resumed")
    for name in launch.env:
        if not _ENV_NAME.match(name):
            raise ValueError(f"not an environment variable name: {name!r}")
    if BOOTSTRAP_END in launch.bootstrap or any(ENV_END in value for value in launch.env.values()):
        raise ValueError("the bootstrap or environment contains the script's own end marker")


def fill(script: str, launch: Launch) -> str:
    """`script` with its `__ENV__`, `__ENV_FLAGS__`, `__LOGIN__`, `__CONTAINER__`, `__IMAGE__` and `__BOOTSTRAP__`."""
    login = ""
    if launch.login is not None:
        # `printf` is the shell's own, so the password is in no process's arguments.
        login = (
            f"printf %s {quote(launch.login.token)} | docker login -u {shlex.quote(launch.login.user)} "
            f"--password-stdin {shlex.quote(launch.login.host)} && "
        )
    return (
        script.replace("__ENV_FLAGS__", " ".join(f"-e {name}" for name in sorted(launch.env)))
        .replace("__LOGIN__", login)
        .replace("__CONTAINER__", CONTAINER)
        .replace("__IMAGE__", shlex.quote(launch.image))
        .replace("__BOOTSTRAP__", launch.bootstrap)
        .replace("__ENV__", "\n".join(f"export {name}={quote(value)}" for name, value in sorted(launch.env.items())))
    )
