"""`ApptainerBuilder`: how the import runs its tool (`krater.compute.image_import`), with a script in its place."""

from __future__ import annotations

import os
import time
from collections import namedtuple
from pathlib import Path

import pytest

from krater.compute import image_import
from krater.compute.image_import import ApptainerBuilder, ImportFailed

SOURCE = "ubuntu@sha256:" + "a" * 64
Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def tool(tmp_path: Path, monkeypatch):
    """Puts a shell script on the PATH as `apptainer`; returns the work folder."""
    monkeypatch.setattr(image_import, "DISK_CHECK_SECONDS", 0.05)
    (tmp_path / "bin").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")

    def write(script: str) -> str:
        path = tmp_path / "bin" / "apptainer"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)
        return str(work)

    return write


def test_the_tool_builds_with_only_the_settings_it_needs(tool, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KRATER_SECRET_KEY", "secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")
    work = tool(f'env > {tmp_path}/env; echo "$@" > {tmp_path}/args')
    ApptainerBuilder(work_dir=work).build_sif(SOURCE, "/x/image.sif")
    said = (tmp_path / "args").read_text().split()
    assert said == ["build", "--force", "--arch", "amd64", "/x/image.sif", f"docker://{SOURCE}"]
    env = (tmp_path / "env").read_text()
    assert "HTTPS_PROXY=http://egress-proxy:3128" in env and "KRATER_" not in env


def test_a_failed_tool_says_why(tool) -> None:
    work = tool("echo partial; echo 'FATAL: no such image' >&2; exit 1")
    with pytest.raises(ImportFailed, match="apptainer build failed: FATAL: no such image"):
        ApptainerBuilder(work_dir=work).build_sif(SOURCE, "/x/image.sif")


def test_a_missing_tool_is_named(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ImportFailed, match="isn't installed"):
        ApptainerBuilder(work_dir=str(tmp_path)).build_sif(SOURCE, "/x/image.sif")


def test_a_tool_that_runs_too_long_is_stopped_with_its_children(tool, tmp_path: Path) -> None:
    ticks = tmp_path / "ticks"
    work = tool(f"(while :; do echo x >> {ticks}; sleep 0.02; done) & sleep 60")
    with pytest.raises(ImportFailed, match="took longer"):
        ApptainerBuilder(work_dir=work, timeout=0.3).build_sif(SOURCE, "/x/image.sif")
    size = ticks.stat().st_size
    time.sleep(0.2)
    assert ticks.stat().st_size == size


@pytest.mark.parametrize(
    ("free", "message"),
    [
        ([50, 50, 9], "only 9.0 GB free"),
        ([90, 90, 29], "more than the 60 GB"),
        ([5], "only 5.0 GB free"),
    ],
)
def test_a_build_that_fills_the_disk_is_stopped(tool, monkeypatch, free: list[int], message: str) -> None:
    work = tool("sleep 60")
    left = [each * 10**9 for each in free]
    monkeypatch.setattr(
        image_import.shutil, "disk_usage", lambda _: Usage(0, 0, left.pop(0) if len(left) > 1 else left[0])
    )
    started = time.monotonic()
    with pytest.raises(ImportFailed, match=message):
        ApptainerBuilder(work_dir=work, max_bytes=60 * 10**9, min_free_bytes=10 * 10**9).build_sif(SOURCE, "/x/i.sif")
    assert time.monotonic() - started < 10
    assert os.listdir(work) == []
