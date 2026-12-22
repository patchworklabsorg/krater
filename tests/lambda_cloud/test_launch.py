"""The Lambda launch script (`krater.lambda_cloud.launch`): what cloud-init runs on a new machine."""

from __future__ import annotations

import os
import shutil
import subprocess
from decimal import Decimal

import pytest

from krater.compute.launch import bootstrap_script
from krater.lambda_cloud.launch import CONTAINER, create_request, user_data
from krater.lambda_cloud.types import LaunchRequest
from krater.providers.launch import ImageLogin, Launch

SHA = "a" * 64
TOKEN = "job-token-5f4e3d2c1b"


def _launch(**changes) -> Launch:
    values = {
        "image": "ghcr.io/example/train:1",
        "disk_gb": 40,
        "label": "krater-lambdatest-0123456789ab-1",
        "bootstrap": bootstrap_script(SHA),
        "box": False,
        "bid_price": None,
        "env": {"KRATER_JOB_TOKEN": TOKEN, "KRATER_RUNNER_URL": "https://krater.example", "NOTE": "it's\nmultiline"},
    }
    values.update(changes)
    return Launch(**values)


def test_the_request_names_the_machine_by_label_and_carries_the_script() -> None:
    request = create_request(_launch())

    assert isinstance(request, LaunchRequest)
    assert request.label == "krater-lambdatest-0123456789ab-1"
    assert request.user_data.startswith("#!/bin/sh\n") and request.image is None


def test_the_script_runs_the_image_with_the_gpus_and_the_bootstrap_as_sh() -> None:
    script = user_data(_launch())

    run = next(line for line in script.splitlines() if line.startswith("docker run"))
    assert f"--name {CONTAINER} --restart unless-stopped --network host $G" in run
    assert "-e KRATER_JOB_TOKEN -e KRATER_RUNNER_URL -e NOTE" in run
    assert "docker pull ghcr.io/example/train:1" in script
    assert 'command -v nvidia-smi >/dev/null 2>&1 && G="--gpus all"' in script
    assert "--entrypoint sh ghcr.io/example/train:1 /krater/bootstrap.sh" in script
    assert bootstrap_script(SHA) in script


def test_the_token_is_only_in_the_root_only_env_file_never_on_a_command_line() -> None:
    script = user_data(_launch())

    lines = [line for line in script.splitlines() if TOKEN in line]
    assert lines == [f"export KRATER_JOB_TOKEN='{TOKEN}'"]
    assert script.index("umask 077") < script.index('cat > "$D/env.sh"')
    assert 'chmod 644 "$D/bootstrap.sh"' in script and 'env.sh"' not in script.split("chmod")[1].split("\n")[0]
    assert "export NOTE='it'\\''s\nmultiline'" in script


def test_an_image_reference_is_quoted_for_the_shell() -> None:
    script = user_data(_launch(image="evil; rm -rf /"))

    assert "docker pull 'evil; rm -rf /'" in script


def test_boxes_bad_names_and_marker_collisions_are_refused() -> None:
    with pytest.raises(ValueError, match="boxes"):
        user_data(_launch(box=True, bootstrap=bootstrap_script(SHA, box=True)))
    with pytest.raises(ValueError, match="environment variable"):
        user_data(_launch(env={"BAD-NAME": "x"}))
    with pytest.raises(ValueError, match="end marker"):
        user_data(_launch(env={"X": "KRATER_ENV_END"}))
    with pytest.raises(ValueError):
        create_request(_launch(label="k" * 65))


def test_a_limit_order_price_is_ignored_lambda_has_none() -> None:
    assert user_data(_launch(bid_price=Decimal("0.5"))) == user_data(_launch())


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")
def test_the_script_is_valid_sh() -> None:
    result = subprocess.run(["sh", "-n"], input=user_data(_launch()), capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name == "nt", reason="the script is a Linux machine's, with Linux paths")
def test_a_private_image_is_pulled_with_a_login_that_isnt_kept(tmp_path) -> None:
    """Runs the pull part of the script with a stand-in `docker` that records its arguments and standard input."""
    login = ImageLogin("krater.example.org", "abc", "kpull_secret")
    script = user_data(_launch(login=login))
    assert [line for line in script.splitlines() if "kpull_secret" in line] == [
        "until printf %s 'kpull_secret' | docker login -u abc --password-stdin krater.example.org && "
        "docker pull ghcr.io/example/train:1; do"
    ]
    assert "docker login" not in user_data(_launch())

    calls = tmp_path / "calls"
    docker = tmp_path / "docker"
    docker.write_text(
        f"""#!/bin/sh
echo "$DOCKER_CONFIG|$*" >> {calls}
if [ "$1" = login ]; then mkdir -p "$DOCKER_CONFIG"; cat > "$DOCKER_CONFIG/config.json"; fi
"""
    )
    docker.chmod(0o755)
    home, log = tmp_path / "krater", tmp_path / "log"
    script = script.replace("/root/krater", str(home)).replace("/var/log/krater-launch.log", str(log))
    subprocess.run(["sh"], input=script, env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, text=True, check=True)

    said = calls.read_text().splitlines()
    assert f"{home}/docker|login -u abc --password-stdin krater.example.org" in said
    assert f"{home}/docker|pull ghcr.io/example/train:1" in said
    assert said[-1].startswith("|run -d")  # without the login's folder
    assert not (home / "docker").exists()
    assert "kpull_secret" not in calls.read_text() + log.read_text()
