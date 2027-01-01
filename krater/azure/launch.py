"""How Azure starts Krater's bootstrap: the one place that knows how an Azure VM runs a job.

The VM is plain Ubuntu 24.04. Its custom data is a shell script that cloud-init runs once as root at the first boot. It
installs Docker from Ubuntu's archive, pulls the job's image and starts it with the bootstrap in place of the image's
entrypoint. From there it is the same as on Vast: the runner runs inside the member's container, and the shell waits
after it until Krater deletes the machine.

- **The container can't reach Azure's own addresses.** The metadata service (169.254.169.254) says which subscription
  the VM is in, and the platform's address (168.63.129.16) serves the VM's own settings, which hold the custom data. The
  rule is in the `raw` table, for all that comes from Docker's bridge, so the container has no `--network host`. It is
  a service that Docker needs in order to start, so it is there again after a restart of the VM. 168.63.129.16 is
  also Azure's DNS server, so the container gets public ones.
- The environment holds the job's runner token, so it is never on a command line (`ps`) or in a log. Azure keeps the
  custom data on the VM's disk, readable by root only, and its metadata service doesn't have it.
- `--restart unless-stopped`: if Azure restarts the VM, Docker starts the container again, and the runner says that it
  restarted on the same machine.
- For Patchwork's private copy of the image, the script signs Docker in with this machine's own login, as on Lambda.

Boxes aren't offered on Azure, so a box launch is refused here.
"""

from __future__ import annotations

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from krater.azure.prices import disk_tier
from krater.azure.types import CreateVm, check_label
from krater.providers import vm_script
from krater.providers.launch import Launch

#: The most bytes of custom data Azure takes.
MAX_CUSTOM_DATA = 65_535

_SCRIPT = """#!/bin/sh
# Krater: start this job's container (krater/azure/launch.py).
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
cat > /usr/local/sbin/krater-block <<'KRATER_BLOCK_END'
#!/bin/sh
set -e
for A in 169.254.0.0/16 168.63.129.16/32 10.0.0.0/8; do
  iptables -w -t raw -C PREROUTING -i docker0 -d "$A" -j DROP 2>/dev/null ||
    iptables -w -t raw -I PREROUTING -i docker0 -d "$A" -j DROP
done
KRATER_BLOCK_END
chmod 755 /usr/local/sbin/krater-block
cat > /etc/systemd/system/krater-block.service <<'KRATER_UNIT_END'
[Unit]
Description=Keep containers away from Azure's own addresses
Before=docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/krater-block
KRATER_UNIT_END
mkdir -p /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/krater.conf <<'KRATER_DROPIN_END'
[Unit]
Requires=krater-block.service
After=krater-block.service
KRATER_DROPIN_END
chmod 644 /etc/systemd/system/krater-block.service /etc/systemd/system/docker.service.d/krater.conf
systemctl daemon-reload
export DEBIAN_FRONTEND=noninteractive
i=0
until apt-get -qq -o DPkg::Lock::Timeout=300 update &&
  apt-get -qq -y -o DPkg::Lock::Timeout=300 install --no-install-recommends iptables docker.io; do
  i=$((i + 1)); [ "$i" -ge 5 ] && { echo "krater: couldn't install Docker"; exit 1; }
  echo "krater: installing Docker failed (try $i); trying again"; sleep 15
done
systemctl start docker
systemctl is-active --quiet krater-block.service || { echo "krater: Azure's addresses aren't blocked"; exit 1; }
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
. "$D/env.sh"
docker run -d --name __CONTAINER__ --restart unless-stopped --dns 1.1.1.1 --dns 9.9.9.9 __ENV_FLAGS__ \\
  -v "$D/bootstrap.sh:/krater/bootstrap.sh:ro" --entrypoint sh __IMAGE__ /krater/bootstrap.sh
echo "krater: started the job's container ($?)"
"""


def custom_data(script: str) -> str:
    """`script` as Azure takes it."""
    data = script.encode()
    if len(data) > MAX_CUSTOM_DATA:
        raise ValueError(f"the machine's first script is {len(data)} bytes, more than Azure's {MAX_CUSTOM_DATA}")
    return base64.b64encode(data).decode()


def throwaway_ssh_key() -> str:
    """A new public key whose private half is dropped here."""
    public = Ed25519PrivateKey.generate().public_key()
    return public.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


def job_script(launch: Launch) -> str:
    vm_script.check(launch, "Azure")
    return vm_script.fill(_SCRIPT, launch)


def create_request(launch: Launch) -> CreateVm:
    """Azure's create request for `launch`. A bid is only what makes it a Spot VM: Azure sets the price."""
    if launch.num_gpus:
        raise ValueError("Krater rents no GPUs on Azure")
    tier = disk_tier(launch.disk_gb)
    if tier is None:
        raise ValueError(f"Azure has no disk for {launch.disk_gb} GB")
    return CreateVm(
        label=check_label(launch.label),
        disk_gb=tier[0],
        custom_data=custom_data(job_script(launch)),
        ssh_public_key=throwaway_ssh_key(),
        spot=launch.bid_price is not None,
    )
