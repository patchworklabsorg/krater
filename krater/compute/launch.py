"""What Krater starts on every machine, whatever the provider: a small bootstrap that fetches and runs Krater's runner.
How the bootstrap gets to run is each provider's (`krater.vast.launch` for Vast's launch modes).

The bootstrap downloads the runner from Krater with curl, wget or Python (whichever the image has), checks its
sha256, and runs it; the runner asks Krater for the command. Each download names itself (`krater-bootstrap`):
Cloudflare in front of Krater refuses Python's default user agent with a 403 (error 1010, seen on staging
2026-11-12), and a slim Python image has no curl or wget to fall back on. Each try is bounded and lands in a `.part`
file that becomes the runner only once complete: on staging (2026-11-12) a host's first download was cut short and
the second hung for ten minutes, past the runner start deadline. Then a job's shell waits forever, whatever
happened: Vast restarts a container whose main process ends, which would rerun the job and keep billing (spike,
2026-10-11), so only Krater ends a machine, by destroying it. If the runner never starts, the scheduler's start
deadline does. A provider that frees the machine when the job's process ends (`Capabilities.ends_on_exit`, a batch
slot) gets no wait: the shell ends with the runner's exit code.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path

from krater.compute.sif import Sif
from krater.models import ComputeJob, ComputeJobKind
from krater.providers.launch import ImageLogin, Launch

RUNNER_PATH = "/runner/v1/krater-runner"

#: Downloads the runner and checks its sha256; leaves OK=1 when it may run.
_FETCH = r"""R=/tmp/krater-runner
U="${KRATER_RUNNER_URL}__PATH__"
P='import sys, urllib.request as u; q = u.Request(sys.argv[1], headers={"User-Agent": "krater-bootstrap"})
d = u.urlopen(q, timeout=30).read()
open(sys.argv[2], "wb").write(d)'
i=0
while [ "$i" -lt 6 ] && [ ! -s "$R" ]; do
  rm -f "$R.part"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL -A krater-bootstrap --connect-timeout 15 --max-time 90 -o "$R.part" "$U" && mv -f "$R.part" "$R"
  elif command -v wget >/dev/null 2>&1; then wget -q -U krater-bootstrap -T 30 -O "$R.part" "$U" && mv -f "$R.part" "$R"
  elif command -v python3 >/dev/null 2>&1; then python3 -c "$P" "$U" "$R.part" && mv -f "$R.part" "$R"
  elif command -v python >/dev/null 2>&1; then python -c "$P" "$U" "$R.part" && mv -f "$R.part" "$R"
  else echo "krater: this image has none of curl, wget or python, so it can't fetch Krater's runner"; break
  fi
  i=$((i + 1))
  [ -s "$R" ] || { echo "krater: fetching the runner failed (try $i); trying again"; sleep 5; }
done
OK=0
if [ -s "$R" ]; then
  if command -v sha256sum >/dev/null 2>&1 && ! echo "__SHA256__  $R" | sha256sum -c - >/dev/null 2>&1; then
    echo "krater: the runner download didn't match its checksum; not running it"
  else
    chmod +x "$R" && OK=1
  fi
fi
"""

#: A job: the shell is the container's main process, runs the runner, then waits forever.
_JOB_TAIL = r"""[ "$OK" = 1 ] && "$R"
echo "krater: waiting for Krater to stop this machine"
while :; do sleep 3600; done"""

#: A job where the provider frees the machine when the process ends: the shell becomes the runner, so the job's exit
#: code is the runner's. A runner that couldn't be fetched fails the job at once.
_EXIT_TAIL = r"""[ "$OK" = 1 ] && exec "$R"
echo "krater: Krater's runner couldn't be fetched; ending the job"
exit 1"""

#: A box: the provider's own init is the main process (it runs sshd), and this runs as its startup script, so the
#: runner goes in the background and the script returns.
_BOX_TAIL = r"""[ "$OK" = 1 ] && nohup "$R" >>/var/log/krater-runner.log 2>&1 &
exit 0"""


def _check_sha(runner_sha256: str) -> None:
    if len(runner_sha256) != 64 or any(c not in "0123456789abcdef" for c in runner_sha256):
        raise ValueError("runner_sha256 must be a lowercase hex sha256")


def bootstrap_script(runner_sha256: str, *, box: bool = False, wait: bool = True) -> str:
    """`wait=False` for a provider that frees the machine when the job's process ends (`Capabilities.ends_on_exit`);
    a box's script returns either way, since the provider's init is the main process."""
    _check_sha(runner_sha256)
    fetch = _FETCH.replace("__PATH__", RUNNER_PATH).replace("__SHA256__", runner_sha256)
    if box:
        return fetch + _BOX_TAIL
    return fetch + (_JOB_TAIL if wait else _EXIT_TAIL)


def launch_for(
    job: ComputeJob,
    *,
    label: str,
    bid_price: Decimal | None,
    env: dict[str, str],
    runner_sha256: str,
    image: str | None = None,
    sif: Sif | None = None,
    login: ImageLogin | None = None,
    wait: bool = True,
) -> Launch:
    """What to start for a job or a box; the provider decides how (`ProviderInfo.create_request`). `image` is the
    reference to pull when it isn't `job.image` (the same image pinned by digest, or Patchwork's copy of it, with
    the `login` that pulls it), and `sif` the file to run instead of it on a provider that runs SIF files.
    `wait=False` where the provider
    frees the machine when the job's process ends (`bootstrap_script`)."""
    box = job.kind is ComputeJobKind.BOX
    return Launch(
        image=image or job.image,
        sif_key=sif.key if sif is not None else None,
        sif_sha256=sif.sha256 if sif is not None else None,
        sif_bytes=sif.bytes if sif is not None else None,
        sif_signed_by=sif.signed_by if sif is not None else None,
        login=login,
        runner_sha256=runner_sha256,
        disk_gb=job.disk_gb,
        label=label,
        bootstrap=bootstrap_script(runner_sha256, box=box, wait=wait),
        box=box,
        bid_price=bid_price,
        env=env,
        num_gpus=job.num_gpus,
        whole_machine=job.cluster_id is not None,
        cluster_id=str(job.cluster_id) if job.cluster_id is not None else None,
        project_id=str(job.project_id),
    )


def job_env(job: ComputeJob, attempt: int, *, runner_url: str, token: str) -> dict[str, str]:
    """What every job's container gets. `KRATER_JOB_TOKEN` lets the runner talk to Krater for this instance only.
    `KRATER_RESUMED=1` on a later attempt; the runner also says so after a restart on the same machine."""
    return {
        "KRATER_JOB_ID": str(job.id),
        "KRATER_ATTEMPT": str(attempt),
        "KRATER_RESUMED": "1" if attempt > 1 else "0",
        "KRATER_RUNNER_URL": runner_url.rstrip("/"),
        "KRATER_JOB_TOKEN": token,
    }


_sha_cache: dict[str, tuple[float, int, str]] = {}


def runner_sha256(path: str) -> str | None:
    """The sha256 of the runner binary at `path` (cached until the file changes), or `None` if it isn't there."""
    file = Path(path)
    try:
        stat = file.stat()
    except OSError:
        return None
    cached = _sha_cache.get(path)
    if cached is not None and cached[:2] == (stat.st_mtime, stat.st_size):
        return cached[2]
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    _sha_cache[path] = (stat.st_mtime, stat.st_size, digest)
    return digest
