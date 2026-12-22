"""How Lambda starts Krater's bootstrap: the one place that knows how a Lambda machine runs a job.

A Lambda machine is a whole VM (Lambda Stack: Ubuntu 24.04 with the NVIDIA driver, Docker and the NVIDIA Container
Toolkit, checked on a live machine 2026-12-20), not a container as on Vast. So the launch's `user_data` is a shell
script cloud-init runs once as root at first boot. It writes the job's environment and Krater's bootstrap to root-only
files, pulls the job's image, and starts it as a container with every GPU (`--gpus all`, which works there with no
setup), the image's entrypoint replaced by `sh` running the bootstrap, as Vast's `args` mode does. From there it is
the same as Vast: the runner runs inside the member's container, and the shell waits after it until Krater
terminates the machine.

- `--restart unless-stopped`: if Lambda restarts the VM, Docker starts the container again and the runner says it
  restarted on the same machine, as on Vast.
- `--network host`: the runner and the job reach the internet as the VM does. Lambda's firewall lets in only SSH
  (22) and ping by default; nothing listens for Krater.
- The environment holds the job's runner token, so it is never on the command line (`ps`) or in a log: the script
  sources it and passes each variable by name (`-e NAME`). Lambda keeps `user_data` on the VM, readable by root only,
  and has no metadata service a container could ask (checked 2026-12-20).
- The bootstrap holds no secret (it reads Krater's URL from the environment), so it is readable by all: an image whose
  `USER` isn't root still runs it.
- For Patchwork's private copy of the image, the script signs Docker in with this machine's own login, from standard
  input and into a configuration folder that it deletes after the pull. The login stops working when the runner starts
  (`krater.compute.pull_login`), so the one left in `user_data` is of no use by then.
- A machine with no NVIDIA driver (a CPU-only type) gets no `--gpus`.

Boxes aren't offered on Lambda (no stop and start), so a box launch is refused here.
"""

from __future__ import annotations

import re
import shlex

from krater.lambda_cloud.types import MAX_NAME, LaunchRequest
from krater.providers.launch import Launch

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: The Docker container's name on the VM.
CONTAINER = "krater-job"

_SCRIPT = """#!/bin/sh
# Krater: start this job's container (krater/lambda_cloud/launch.py).
umask 077
D=/root/krater
mkdir -p "$D"
exec >>/var/log/krater-launch.log 2>&1
cat > "$D/env.sh" <<'KRATER_ENV_END'
__ENV__
KRATER_ENV_END
export DOCKER_CONFIG="$D/docker"
cat > "$D/bootstrap.sh" <<'KRATER_BOOTSTRAP_END'
__BOOTSTRAP__
KRATER_BOOTSTRAP_END
chmod 644 "$D/bootstrap.sh"
i=0
until docker info >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -gt 150 ] && { echo "krater: Docker never started"; exit 1; }
  sleep 2
done
i=0
until __LOGIN__docker pull __IMAGE__; do
  i=$((i + 1)); [ "$i" -ge 5 ] && { echo "krater: couldn't pull the image"; exit 1; }
  echo "krater: pulling the image failed (try $i); trying again"; sleep 15
done
rm -rf "$D/docker"
unset DOCKER_CONFIG
G=""
command -v nvidia-smi >/dev/null 2>&1 && G="--gpus all"
. "$D/env.sh"
docker run -d --name __CONTAINER__ --restart unless-stopped --network host $G __ENV_FLAGS__ \\
  -v "$D/bootstrap.sh:/krater/bootstrap.sh:ro" --entrypoint sh __IMAGE__ /krater/bootstrap.sh
echo "krater: started the job's container ($?)"
"""


def _quote(value: str) -> str:
    """A single-quoted sh word: any value, newlines included, read back exactly."""
    return "'" + value.replace("'", "'\\''") + "'"


def user_data(launch: Launch) -> str:
    """The cloud-init script for `launch` (see the module docstring)."""
    if launch.box:
        raise ValueError("Lambda machines can't be boxes: they can't be stopped and resumed")
    for name in launch.env:
        if not _ENV_NAME.match(name):
            raise ValueError(f"not an environment variable name: {name!r}")
    if "KRATER_BOOTSTRAP_END" in launch.bootstrap or any("KRATER_ENV_END" in v for v in launch.env.values()):
        raise ValueError("the bootstrap or environment contains the script's own end marker")
    env = "\n".join(f"export {name}={_quote(value)}" for name, value in sorted(launch.env.items()))
    flags = " ".join(f"-e {name}" for name in sorted(launch.env))
    image = shlex.quote(launch.image)
    login = ""
    if launch.login is not None:
        # `printf` is the shell's own, so the password is in no process's arguments.
        login = (
            f"printf %s {_quote(launch.login.password)} | docker login -u {shlex.quote(launch.login.user)} "
            f"--password-stdin {shlex.quote(launch.login.host)} && "
        )
    return (
        _SCRIPT.replace("__ENV_FLAGS__", flags)
        .replace("__LOGIN__", login)
        .replace("__CONTAINER__", CONTAINER)
        .replace("__IMAGE__", image)
        .replace("__BOOTSTRAP__", launch.bootstrap)
        .replace("__ENV__", env)
    )


def create_request(launch: Launch) -> LaunchRequest:
    """Lambda's launch request for `launch`: the label names the machine, the script starts the job."""
    if not 0 < len(launch.label) <= MAX_NAME:
        raise ValueError(f"a Lambda machine's name is 1 to {MAX_NAME} characters: {launch.label!r}")
    return LaunchRequest(label=launch.label, user_data=user_data(launch))
