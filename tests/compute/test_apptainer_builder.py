"""`ApptainerBuilder`: how the import runs its tool (`krater.compute.image_import`), with a script in its place."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from krater.compute import image_import
from krater.compute.image_import import ApptainerBuilder, ImportFailed, ImportStopped, NotReady

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the import worker, its shell tool and its locks are Linux")

PROXY = "http://egress-proxy:3128"
SOURCE = "ubuntu@sha256:" + "a" * 64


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
    monkeypatch.setenv("NO_PROXY", "storage")
    work = tool(f'env > {tmp_path}/env; echo "$@" > {tmp_path}/args')
    ApptainerBuilder(work_dir=work, proxy=PROXY).build_sif(SOURCE, "/x/image.sif")
    said = (tmp_path / "args").read_text().split()
    assert said == ["build", "--force", "--arch", "amd64", "/x/image.sif", f"docker://{SOURCE}"]
    env = (tmp_path / "env").read_text().splitlines()
    # Plain HTTP too: the storage and the database answer it on their forwarded ports.
    assert {f"{name}={PROXY}" for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")} <= set(env)
    assert not [line for line in env if line.startswith(("KRATER_", "NO_PROXY"))]
    assert "HTTP_PROXY" not in os.environ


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


GB = 10**9


@pytest.mark.parametrize(
    ("free", "message"),
    [
        ([(50 * GB, 900, 1000)] * 2 + [(9 * GB, 900, 1000)], "only 9.0 GB free"),
        ([(90 * GB, 900, 1000)] * 2 + [(29 * GB, 900, 1000)], "more than the 60 GB"),
        ([(5 * GB, 900, 1000)], "only 5.0 GB free"),
        ([(90 * GB, 900, 1000)] * 2 + [(90 * GB, 99, 1000)], "room for only 99 more files"),
        ([(90 * GB, 900, 1000)] * 2 + [(90 * GB, 399, 1000)], "more than the 500 files"),
        ([(90 * GB, 99, 1000)], "room for only 99 more files"),
    ],
)
def test_a_build_that_fills_the_disk_is_stopped(tool, monkeypatch, free: list, message: str) -> None:
    work = tool("sleep 60")
    monkeypatch.setattr(ApptainerBuilder, "_free", lambda _: free.pop(0) if len(free) > 1 else free[0])
    builder = ApptainerBuilder(
        work_dir=work, max_bytes=60 * GB, min_free_bytes=10 * GB, max_files=500, min_free_files=100
    )
    started = time.monotonic()
    with pytest.raises(ImportFailed, match=message):
        builder.build_sif(SOURCE, "/x/i.sif")
    assert time.monotonic() - started < 10
    assert os.listdir(work) == []


@pytest.mark.parametrize(
    "free",
    [
        [(90 * GB, 0, 0)],  # btrfs: no count
        [(90 * GB, 9000, 10_000)] * 2 + [(80 * GB, 90, 1000)],  # ZFS, XFS: the count follows the free space
    ],
)
def test_files_have_no_limit_where_the_file_system_holds_no_fixed_number(tool, monkeypatch, free: list) -> None:
    work = tool("sleep 0.4")
    monkeypatch.setattr(ApptainerBuilder, "_free", lambda _: free.pop(0) if len(free) > 1 else free[0])
    ApptainerBuilder(work_dir=work, max_files=500, min_free_files=100).build_sif(SOURCE, "/x/i.sif")


def test_the_free_space_is_the_work_disks(tmp_path: Path) -> None:
    disk = os.statvfs(tmp_path)
    free, files, room = ApptainerBuilder(work_dir=str(tmp_path))._free()
    assert room == disk.f_files and files <= room and free <= disk.f_blocks * disk.f_frsize


def test_a_stopping_worker_stops_the_build_and_cleans_up(tool, tmp_path: Path) -> None:
    ticks = tmp_path / "ticks"
    work = tool(f"(while :; do echo x >> {ticks}; sleep 0.02; done) & sleep 60")
    started = time.monotonic()
    with pytest.raises(ImportStopped):
        ApptainerBuilder(work_dir=work, should_stop=lambda: ticks.exists()).build_sif(SOURCE, "/x/i.sif")
    assert time.monotonic() - started < 10 and os.listdir(work) == []


def test_folders_of_builds_that_were_cut_off_are_deleted(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    work = tmp_path / "work"
    closed = work / "krater-apptainer-1" / "rootfs" / "closed"
    closed.mkdir(parents=True)
    (closed / "file").write_text("x")
    (closed.parent / "link").symlink_to(outside)
    closed.chmod(0)
    (work / "krater-sif-1").mkdir()
    (work / "krater-check-1").mkdir()
    with image_import.work_folder(str(work)):
        assert set(os.listdir(work)) == {"krater-check-1", image_import.WORK_LOCK}
    assert outside.stat().st_mode & 0o777 == 0o500


def test_a_folder_that_stays_stops_imports(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "krater-sif-1").mkdir()
    monkeypatch.setattr(image_import.shutil, "rmtree", lambda *_, **__: None)
    with pytest.raises(NotReady, match="can't delete"), image_import.work_folder(str(tmp_path)):
        pass


def test_a_work_folder_in_use_is_left_alone(tmp_path: Path) -> None:
    with image_import.work_folder(str(tmp_path)):
        (tmp_path / "krater-sif-1").mkdir()
        with pytest.raises(NotReady, match="still using"), image_import.work_folder(str(tmp_path)):
            pass
        assert (tmp_path / "krater-sif-1").exists()
    with image_import.work_folder(str(tmp_path)):
        assert not (tmp_path / "krater-sif-1").exists()


def test_the_tools_say_their_versions(tool) -> None:
    tool("echo apptainer version 1.6.1")
    assert image_import.tool_versions()[0] == "apptainer version 1.6.1"
