"""Images for the scan's tests, and small scripts in the place of `trivy` and `sqfs2tar`. The scripts know what a test
needs and no more; `python -m krater.compute.check_imports` runs the real ones (docs/compute/images.md, "Scanning")."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import struct
import sys
import tarfile
from datetime import datetime
from pathlib import Path

from krater.compute.image_scanner import _SIF_DESCRIPTOR, _SIF_HEADER

#: What must show up nowhere. Made for each run, and no key at all.
SECRET = base64.b64encode(os.urandom(48)).decode()
KEY = f"-----BEGIN PRIVATE KEY-----\n{SECRET}\n-----END PRIVATE KEY-----\n".encode()
FIXABLE = {"id": "CVE-1", "severity": "CRITICAL", "package": "torch", "installed": "1.0", "fixed": "2.0"}
UNFIXABLE = {"id": "CVE-2", "severity": "HIGH", "package": "bash", "installed": "5", "fixed": ""}

#: Reads the layers of an OCI layout as Trivy does: every file of every layer, deleted later or not. What it prints
#: quotes the image, like Trivy's own output. Its database is a list of vulnerabilities; the file `packages` in an image
#: names the packages it has.
_TRIVY = """#!{python}
import json, os, shutil, sys, tarfile
here, args = os.path.dirname(os.path.abspath(__file__)), sys.argv[1:]
value = lambda name: args[args.index(name) + 1]
with open(os.path.join(here, "calls"), "a") as log:
    log.write(json.dumps({{"args": args, "env": dict(os.environ)}}) + "\\n")
database = os.path.join(value("--cache-dir"), "db")
if "--download-db-only" in args:
    if not os.path.exists(os.path.join(here, "db")):
        sys.exit("no way out")
    shutil.copytree(os.path.join(here, "db"), database)
    sys.exit()
blob = lambda digest: os.path.join(value("--input"), "blobs", "sha256", digest.split(":")[1])
index = json.load(open(os.path.join(value("--input"), "index.json")))
manifest = json.load(open(blob(index["manifests"][0]["digest"])))
known, said = json.load(open(os.path.join(database, "trivy.db"))), []
for layer in manifest["layers"]:
    with tarfile.open(blob(layer["digest"])) as tar:
        for member in tar:
            text = tar.extractfile(member).read().decode() if member.isfile() else ""
            print(text)
            print(text, file=sys.stderr)
            if "PRIVATE KEY" in text:
                said.append({{"secret": "private-key", "title": "Asymmetric Private Key", "path": "/" + member.name}})
            if member.name == "packages":
                said += [each for each in known if each["package"] in text.split()]
if os.path.exists(os.path.join(here, "broken")):
    sys.exit(1)
with open(value("--output"), "w") as file:
    file.writelines(json.dumps(each) + "\\n" for each in said)
"""

#: The "squashfs" is a tar already. The file `said` holds what it says.
_SQFS2TAR = """#!/bin/sh
[ -e "$(dirname "$0")/said" ] && cat "$(dirname "$0")/said" >&2
cat "$1"
"""


class Tools:
    """Puts the scripts on the PATH. `work` is the import worker's work folder."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.bin, self.work = tmp_path / "bin", tmp_path / "work"
        for folder in (self.bin, self.work):
            folder.mkdir()
        for name, text in (("trivy", _TRIVY.format(python=sys.executable)), ("sqfs2tar", _SQFS2TAR)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.bin}:{os.environ['PATH']}")

    def publish(self, vulnerabilities: list[dict], updated: datetime, *, version: int = 2) -> None:
        """The database that a download gets."""
        (self.bin / "db").mkdir(exist_ok=True)
        (self.bin / "db" / "trivy.db").write_text(json.dumps(vulnerabilities))
        said = {"Version": version, "UpdatedAt": updated.isoformat(), "DownloadedAt": updated.isoformat()}
        (self.bin / "db" / "metadata.json").write_text(json.dumps(said))

    def break_scans(self, broken: bool = True) -> None:
        (self.bin / "broken").touch() if broken else (self.bin / "broken").unlink()

    def calls(self) -> list[dict]:
        path = self.bin / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def scans(self) -> list[dict]:
        return [each for each in self.calls() if "--download-db-only" not in each["args"]]


def digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


def tar(**files: bytes) -> bytes:
    """An uncompressed tar with `files`; `__` in a name is a slash."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, body in files.items():
            info = tarfile.TarInfo(name.replace("__", "/"))
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return out.getvalue()


def layer(**files: bytes) -> bytes:
    return gzip.compress(tar(**files), mtime=0)


def manifest_of(layers: list[bytes], config: dict | None = None) -> tuple[dict, dict[str, bytes]]:
    """An image's manifest, and its blobs by digest."""
    said = json.dumps(config or {}).encode()
    entries = [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": digest(each), "size": len(each)}
               for each in layers]  # fmt: skip
    manifest = {"schemaVersion": 2, "config": {"digest": digest(said), "size": len(said)}, "layers": entries}
    return manifest, {digest(each): each for each in [said, *layers]}


def sif(
    file_system: bytes,
    *,
    partitions: list[tuple[int, int]] | None = None,
    magic: bytes = b"SIF_MAGIC\0",
    arch: bytes = b"02\0",
    besides: tuple[bytes, ...] = (),
    signatures: tuple[int, ...] = (),
    group: int = 0xF0000001,
) -> bytes:
    """A SIF with one descriptor for each of `partitions` (file system type, partition type), all of the same bytes, one
    for each of `besides`, as for a definition text, in the object group `group`, and one with each number of
    `signatures`."""
    partitions = [(1, 2)] if partitions is None else partitions
    count = len(partitions) + len(besides) + len(signatures)
    start = _SIF_HEADER.size + _SIF_DESCRIPTOR.size * count
    header = _SIF_HEADER.pack(
        b"#!/usr/bin/env run-singularity\n", magic, b"01\0", b"02\0", b"\0" * 16,
        0, 0, 0, count, _SIF_HEADER.size, _SIF_DESCRIPTOR.size * count, start, len(file_system),
    )  # fmt: skip
    described = b"".join(
        _SIF_DESCRIPTOR.pack(
            0x4004, True, 1, 1, 0, start, len(file_system), len(file_system), 0, 0, 0, 0, b"",
            struct.pack("<ii", *each) + arch,
        )
        for each in partitions
    )  # fmt: skip
    at = start + len(file_system)
    for each in besides:
        described += _SIF_DESCRIPTOR.pack(0x4001, True, 1, group, 0, at, len(each), len(each), 0, 0, 0, 0, b"", b"")
        at += len(each)
    for number in signatures:
        described += _SIF_DESCRIPTOR.pack(0x4005, True, number, 0xF0000000, 1, start, 1, 1, 0, 0, 0, 0, b"", b"")
    return header + described + file_system + b"".join(besides)
