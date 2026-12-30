"""The first boot's script (`krater.azure.launch`): what cloud-init runs on a new Azure machine."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from decimal import Decimal

import pytest

from krater.azure.launch import create_request, custom_data, job_script
from krater.compute.launch import bootstrap_script
from krater.providers.launch import ImageLogin, Launch
from krater.providers.vm_script import CONTAINER

SHA = "a" * 64
TOKEN = "job-token-5f4e3d2c1b"


def _launch(**changes) -> Launch:
    values = {
        "image": "ghcr.io/example/train:1",
        "disk_gb": 40,
        "label": "krater-azuretest-0123456789ab-1",
        "bootstrap": bootstrap_script(SHA),
        "box": False,
        "bid_price": None,
        "num_gpus": 0,
        "env": {"KRATER_JOB_TOKEN": TOKEN, "KRATER_RUNNER_URL": "https://krater.example", "NOTE": "it's\nmultiline"},
    }
    return Launch(**(values | changes))


def test_the_request_names_the_machine_by_label_and_carries_the_script() -> None:
    request = create_request(_launch())

    assert (request.label, request.disk_gb, request.spot) == ("krater-azuretest-0123456789ab-1", 64, False)
    assert base64.b64decode(request.custom_data).decode() == job_script(_launch())
    assert request.ssh_public_key.startswith("ssh-ed25519 ")
    assert create_request(_launch(bid_price=Decimal("0.03"))).spot
    assert create_request(_launch()).ssh_public_key != request.ssh_public_key


def test_the_token_is_only_in_the_root_only_env_file_never_on_a_command_line() -> None:
    script = job_script(_launch())

    assert [line for line in script.splitlines() if TOKEN in line] == [f"export KRATER_JOB_TOKEN='{TOKEN}'"]
    assert script.index("umask 077") < script.index('cat > "$D/env.sh"')
    run = script[script.index("docker run") :]
    assert "-e KRATER_JOB_TOKEN -e KRATER_RUNNER_URL -e NOTE" in run


def test_the_container_cant_reach_azures_own_addresses() -> None:
    script = job_script(_launch())

    for address in ("169.254.0.0/16", "168.63.129.16/32", "10.0.0.0/8"):
        assert address in script
    assert "-t raw -I PREROUTING -i docker0" in script and "--network host" not in script
    # Docker can't start without the rule, after a restart of the VM too, and has other DNS servers.
    assert "Requires=krater-block.service" in script and "--dns 1.1.1.1" in script
    assert script.index("krater-block.service || {") < script.index("docker run -d")
    assert f"--name {CONTAINER} --restart unless-stopped" in script


def test_a_private_image_is_pulled_with_the_machines_own_login() -> None:
    login = ImageLogin(host="registry.example", user="machine", token="pull-secret-77")
    script = job_script(_launch(login=login))

    # `printf` is the shell's own, so the password is in no process's arguments.
    assert script.count("pull-secret-77") == 1 and "printf %s 'pull-secret-77' | docker login" in script
    assert script.index('rm -rf "$D/docker"') < script.index("docker run -d")


def test_what_azure_cant_run_is_refused() -> None:
    with pytest.raises(ValueError, match="GPUs"):
        create_request(_launch(num_gpus=1))
    with pytest.raises(ValueError, match="boxes"):
        create_request(_launch(box=True, bootstrap=bootstrap_script(SHA, box=True)))
    with pytest.raises(ValueError, match="no disk"):
        create_request(_launch(disk_gb=4000))
    with pytest.raises(ValueError):
        create_request(_launch(label="krater/job."))
    with pytest.raises(ValueError, match="more than Azure's"):
        custom_data("x" * 70_000)


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh here")
def test_the_script_is_valid_sh(tmp_path) -> None:
    path = tmp_path / "script.sh"
    path.write_text(job_script(_launch()), encoding="utf-8", newline="\n")

    done = subprocess.run([shutil.which("sh"), "-n", str(path)], capture_output=True, text=True, env=os.environ)

    assert done.returncode == 0, done.stderr
