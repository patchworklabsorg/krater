"""Looking inside an image for secrets and packages with known vulnerabilities (docs/compute/images.md, "Scanning"):
the only code that runs Trivy.

Everything in an image is hostile. Nothing of it is unpacked on the disk: Trivy reads the layers as they are, from an
OCI layout that `lay_out` writes, and a SIF becomes such a layout with one layer (`TrivyScanner.scan_sif`). Trivy gets a
short environment with no credentials and no proxy, so it reaches nothing, and the import worker's limits on time and
disk (`ApptainerBuilder.run`).

A secret itself never leaves Trivy: its output template (`_TEMPLATE`) has the type and the path only, and what it prints
goes in no error.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import struct
import tarfile
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Protocol

from krater.compute.image_import import ApptainerBuilder, ImportFailed, NotReady

logger = logging.getLogger(__name__)

#: Holds up every other project's images, so it is short. A 4 GB CUDA image takes about 75 seconds (docs, "Measured").
TIMEOUT_SECONDS = 45 * 60
#: Go's own target for Trivy's memory. The import worker may have 2 GB in all.
MEMORY_TARGET = "1200MiB"
DB_REPOSITORIES = ("ghcr.io/aquasecurity/trivy-db:2", "mirror.gcr.io/aquasec/trivy-db:2")
#: Where the vulnerability database stays between runs, in the work folder. Not one of `image_import.WORK_PREFIXES`.
DB_FOLDER = "krater-trivy"
DB_REFRESH = timedelta(hours=24)
#: After a download that failed, while an older one still serves. It has over 100 MB.
DB_RETRY = timedelta(hours=1)
#: It is published every few hours. An older one misses too much to call an image clean.
DB_MAX_AGE = timedelta(days=7)
#: It has 1.9 GB. A small one would find nothing, and every image would look clean.
DB_MIN_BYTES = 500 * 10**6
MAX_REPORT_BYTES = 16 << 20
MAX_FINDINGS = 5000
MAX_TEXT = 200
PRIVATE_KEY = "private-key"
#: The file that holds the text of the image's config in the layer that Krater adds, and what a member reads instead.
CONFIG_FILE = "krater-image-config.txt"
CONFIG_NAME = "the image's settings (ENV, LABEL or a build step)"

#: One JSON object on each line. Trivy's own reports quote the lines around a secret, so none of those.
_TEMPLATE = """{{- range . }}{{ $target := .Target }}{{ range .Secrets }}
{"secret":{{ .RuleID | toJson }},"title":{{ .Title | toJson }},"path":{{ $target | toJson }}}
{{- end }}{{ range .Vulnerabilities }}{{ if or (eq .Severity "HIGH") (eq .Severity "CRITICAL") }}
{"id":{{ .VulnerabilityID | toJson }},"severity":{{ .Severity | toJson }},"package":{{ .PkgName | toJson }},\
"installed":{{ .InstalledVersion | toJson }},"fixed":{{ .FixedVersion | toJson }}}
{{- end }}{{ end }}{{ end }}
"""

_BREAK = r"(?:\\[nr]|\s){1,8}"
_HEADER = rf"(?:Proc-Type|DEK-Info|Version|Comment|MessageID|Hash|Charset): [^\\\r\n]{{0,150}}{_BREAK}"
_BASE64 = "[A-Za-z0-9+/=]{40}"


def _key_rule(name: str, title: str, keyword: str, regex: str) -> dict:
    rule = {"id": f"{PRIVATE_KEY}-{name}", "category": "AsymmetricPrivateKey", "title": title, "severity": "HIGH"}
    return rule | {"keywords": [keyword], "regex": regex}


#: Trivy's own rule for private keys knows no key with headers (an encrypted PEM, a PGP key) and no PuTTY key.
_RULES = {
    "rules": [
        _key_rule(
            "headers",
            "Asymmetric Private Key",
            "PRIVATE KEY",
            rf"-----BEGIN[ A-Z0-9]{{0,40}}PRIVATE KEY(?: BLOCK)?-----{_BREAK}(?:{_HEADER}){{1,6}}{_BASE64}",
        ),
        _key_rule("putty", "PuTTY Private Key", "Private-Lines", rf"Private-Lines: ?[0-9]{{1,4}}{_BREAK}{_BASE64}"),
    ]
}

_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
_CONFIG = "application/vnd.oci.image.config.v1+json"
_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"


class ScanFailed(ImportFailed):
    """The scanner didn't finish, so nobody knows what is in the image. The message has nothing from the image."""


@dataclass
class Findings:
    #: Each {"type", "title", "path"}. `type` is `PRIVATE_KEY` for every kind of private key.
    secrets: list[dict]
    #: High and critical ones, each {"id", "severity", "package", "installed", "fixed"}; `fixed` is empty without a fix.
    vulnerabilities: list[dict]
    #: The scanner's version and the date of its database.
    scanner: str


class Scanner(Protocol):
    def prepare(self, now: datetime) -> None:
        """Get ready for a scan. Raises `NotReady` when this worker can scan nothing now, whatever the image."""
        ...

    def scan_layers(self, folder: str, manifest: dict) -> Findings:
        """Scan the image of `manifest`, whose config and layers are in `folder`, each at `blob_path`."""
        ...

    def scan_sif(self, path: str) -> Findings:
        """Scan the file system of the SIF at `path`: all that a machine running it can see."""
        ...


def blob_path(folder: str, digest: str) -> str:
    return os.path.join(folder, "blobs", "sha256", digest.removeprefix("sha256:"))


def lay_out(folder: str, manifest: dict) -> None:
    """Make `folder`, which has the image's blobs, an OCI layout for Trivy. It is not the image's own manifest and
    config, because Trivy would believe them:

    - It looks for no secrets in the layers it takes for a base image's, by the config's history. So that is left out.
    - It scans two layers with the same diff id once. So each layer gets an id by its place.

    What the config says (ENV, labels, build steps) goes in one more layer, as a text file."""
    with open(blob_path(folder, manifest["config"]["digest"]), encoding="utf-8", errors="replace") as file:
        try:
            said = "\n".join(_texts(json.load(file)))
        except (ValueError, RecursionError):
            raise ScanFailed("The image's config isn't JSON.") from None
    # The spaces and the filter: Trivy takes a file with a control character near its start for a binary one.
    text = " " * 400 + "\n" + re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", said)
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        body = text.encode("utf-8", "replace")
        info = tarfile.TarInfo(CONFIG_FILE)
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    layers = [*(manifest.get("layers") or []), _add(folder, packed.getvalue(), _LAYER)]
    ids = [_digest(f"layer {number}".encode()) for number in range(len(layers))]
    config = {"architecture": "amd64", "os": "linux", "config": {}, "rootfs": {"type": "layers", "diff_ids": ids}}
    whole = {
        "schemaVersion": 2,
        "mediaType": _MANIFEST,
        "config": _add(folder, json.dumps(config).encode(), _CONFIG),
        "layers": [{key: layer[key] for key in ("mediaType", "digest", "size")} for layer in layers],
    }
    index = {"schemaVersion": 2, "manifests": [_add(folder, json.dumps(whole).encode(), _MANIFEST)]}
    for name, value in (("index.json", index), ("oci-layout", {"imageLayoutVersion": "1.0.0"})):
        with open(os.path.join(folder, name), "w") as file:
            json.dump(value, file)


def _texts(value: object, name: str = "") -> list[str]:
    if isinstance(value, dict):
        return [text for key, each in value.items() for text in _texts(each, key)]
    if isinstance(value, list):
        return [text for each in value for text in _texts(each)]
    return [f"{name}={value}" if name else value] if isinstance(value, str) else []


def _digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _add(folder: str, body: bytes, media_type: str) -> dict:
    digest = _digest(body)
    os.makedirs(os.path.dirname(blob_path(folder, digest)), exist_ok=True)
    with open(blob_path(folder, digest), "wb") as file:
        file.write(body)
    return {"mediaType": media_type, "digest": digest, "size": len(body)}


# -- SIF files -------------------------------------------------------------------------------------------------------
# sylabs/sif `pkg/sif/sif.go`: a header of 128 bytes, and descriptors of 585, little-endian and packed.

_SIF_HEADER = struct.Struct("<32s10s3s3s16s8q")
_SIF_DESCRIPTOR = struct.Struct("<i?IIIqqqqqqq128s384s")
_SIF_PARTITION = 0x4004
_SQUASHFS, _PRIMARY = 1, 2
_MAX_DESCRIPTORS = 1000


def sif_partition(path: str) -> tuple[int, int]:
    """Where the file system of the SIF at `path` is: its offset and size. A SIF with any other partition is refused:
    Apptainer lays an overlay partition over the file system, and a scan would miss what is in it."""
    refused = ScanFailed("The SIF isn't one that Krater can scan: it must hold one squashfs partition and no other.")
    total = os.path.getsize(path)
    found = []
    with open(path, "rb") as file:
        try:
            header = _SIF_HEADER.unpack(file.read(_SIF_HEADER.size))
            count, start = header[8], header[9]
            if header[1] != b"SIF_MAGIC\x00" or not 0 < count <= _MAX_DESCRIPTORS or not 0 < start < total:
                raise refused
            file.seek(start)
            for _ in range(count):
                kind, used, *_ids, at, size, _padded, _c, _m, _u, _g, _name, extra = _SIF_DESCRIPTOR.unpack(
                    file.read(_SIF_DESCRIPTOR.size)
                )
                if used and kind == _SIF_PARTITION:
                    found.append((*struct.unpack("<ii", extra[:8]), at, size))
        except struct.error:
            raise refused from None
    if len(found) != 1:
        raise refused
    file_system, part, at, size = found[0]
    if (file_system, part) != (_SQUASHFS, _PRIMARY) or at <= 0 or size <= 0 or at + size > total:
        raise refused
    return at, size


# -- Trivy -----------------------------------------------------------------------------------------------------------


@dataclass
class TrivyScanner:
    #: How a tool runs here: the work folder, its limits, and the proxy, which only the database's download gets.
    tool: ApptainerBuilder
    version: str = "0.77.0"

    def __post_init__(self) -> None:
        self.tool = replace(self.tool, timeout=min(self.tool.timeout, TIMEOUT_SECONDS))
        self.folder = os.path.join(self.tool.work_dir or tempfile.gettempdir(), DB_FOLDER)

    def prepare(self, now: datetime) -> None:
        """Fetch the vulnerability database once a day. One that can't be fetched, or that looks wrong, leaves the one
        that is there, until that is too old."""
        os.makedirs(self.folder, exist_ok=True)
        have, failed = _database(self.folder), os.path.join(self.folder, "failed")
        waits = os.path.exists(failed) and now.timestamp() - os.path.getmtime(failed) < DB_RETRY.total_seconds()
        if have is None or (now - have["fetched"] >= DB_REFRESH and not waits):
            # One by one: Trivy itself goes on to the next only for some errors.
            if not any(self._fetch(each, have, now) for each in DB_REPOSITORIES):
                with open(failed, "w"):
                    os.utime(failed, (now.timestamp(), now.timestamp()))
            have = _database(self.folder)
        if have is None or now - have["updated"] > DB_MAX_AGE:
            raise NotReady(
                "The image scanner has no vulnerability database of the last "
                f"{DB_MAX_AGE.days} days, and Krater couldn't fetch one from "
                f"{' or '.join(each.split('/')[0] for each in DB_REPOSITORIES)}."
            )

    def _fetch(self, repository: str, have: dict | None, now: datetime) -> bool:
        try:
            with tempfile.TemporaryDirectory(prefix="krater-scan-", dir=self.tool.work_dir) as scratch:
                command = ["image", "--download-db-only", "--db-repository", repository, "--timeout", "10m"]
                self._run(command, scratch, scratch, self.tool.env(scratch))
                new = _database(scratch)
                if new is None or new["bytes"] < DB_MIN_BYTES or new["updated"] > now + timedelta(days=1):
                    raise ScanFailed("The new vulnerability database isn't one that Krater can use.")
                if have is not None and new["updated"] < have["updated"]:
                    raise ScanFailed("The new vulnerability database is older than the one Krater has.")
                os.makedirs(os.path.join(self.folder, "db"), exist_ok=True)
                for name in ("trivy.db", "metadata.json"):
                    os.replace(os.path.join(scratch, "db", name), os.path.join(self.folder, "db", name))
        except (ImportFailed, OSError) as exc:
            # The message is Krater's own, with nothing of what Trivy printed.
            logger.warning("krater.image_scanner: no vulnerability database from %s: %s", repository, exc)
            return False
        return True

    def scan_layers(self, folder: str, manifest: dict) -> Findings:
        lay_out(folder, manifest)
        with tempfile.TemporaryDirectory(prefix="krater-scan-", dir=self.tool.work_dir) as scratch:
            paths = {name: os.path.join(scratch, name) for name in ("report", "report.tpl", "rules")}
            for name, text in (("report.tpl", _TEMPLATE), ("rules", json.dumps(_RULES))):
                with open(paths[name], "w") as file:
                    file.write(text)
            env = {name: value for name, value in self.tool.env(scratch).items() if "PROXY" not in name.upper()}
            command = [
                *("image", "--input", folder, "--scanners", "vuln,secret", "--secret-config", paths["rules"]),
                *("--format", "template", "--template", f"@{paths['report.tpl']}", "--output", paths["report"]),
                *("--skip-db-update", "--offline-scan", "--cache-backend", "memory", "--parallel", "1"),
                # Trivy finds what a JAR is in a second database of over 1 GB.
                *("--skip-files", "**/*.{jar,war,ear,par}", "--timeout", f"{TIMEOUT_SECONDS}s"),
            ]
            self._run(command, self.folder, scratch, env)
            findings = _read_report(paths["report"])
        have = _database(self.folder)
        findings.scanner = f"Trivy {self.version}, database of {have['updated']:%Y-%m-%d}" if have else ""
        return findings

    def scan_sif(self, path: str) -> Findings:
        at, size = sif_partition(path)
        with tempfile.TemporaryDirectory(prefix="krater-scan-", dir=self.tool.work_dir) as scratch:
            layer = _add(scratch, b"", _LAYER)  # its file is written over below; nothing checks this digest
            packed, squashfs = blob_path(scratch, layer["digest"]), os.path.join(scratch, "squashfs")
            with open(path, "rb") as source, open(squashfs, "wb") as file:
                source.seek(at)
                _copy(source, file, size)
            # A tar stream, never files: an image can hold devices, links to anywhere and files that nobody may read.
            script = 'sqfs2tar "$1" | gzip -1 > "$2"'
            command = ["bash", "-o", "pipefail", "-c", script, "bash", squashfs, packed]
            try:
                self.tool.run(command, self.tool.env(scratch), hidden_as="Reading the SIF")
            except ImportFailed as exc:
                raise ScanFailed(str(exc)) from None
            os.unlink(squashfs)
            layer["size"] = os.path.getsize(packed)
            return self.scan_layers(scratch, {"config": _add(scratch, b"{}", _CONFIG), "layers": [layer]})

    def _run(self, arguments: list[str], cache: str, home: str, env: dict[str, str]) -> None:
        # First in line when the container runs out of memory: the worker itself must live to count the try.
        first = 'echo 1000 > /proc/self/oom_score_adj; exec "$@"'
        always = ["--cache-dir", cache, "--quiet", "--disable-telemetry", "--skip-version-check"]
        env = env | {"GOMEMLIMIT": MEMORY_TARGET, "TMPDIR": home}
        try:
            self.tool.run(["sh", "-c", first, "sh", "trivy", *arguments, *always], env, hidden_as="The image scanner")
        except ImportFailed as exc:
            raise ScanFailed(str(exc)) from None


def _copy(source: io.BufferedReader, file: io.BufferedWriter, size: int) -> None:
    while size > 0 and (chunk := source.read(min(size, 1 << 20))):
        file.write(chunk)
        size -= len(chunk)


def _database(folder: str) -> dict | None:
    """What the database in `folder` says about itself, or `None` for none that Trivy can use."""
    try:
        with open(os.path.join(folder, "db", "metadata.json")) as file:
            said = json.load(file)
        if said["Version"] != 2:
            return None
        return {
            "updated": datetime.fromisoformat(said["UpdatedAt"]),
            "fetched": datetime.fromisoformat(said["DownloadedAt"]),
            "bytes": os.path.getsize(os.path.join(folder, "db", "trivy.db")),
        }
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _read_report(path: str) -> Findings:
    if not os.path.exists(path) or os.path.getsize(path) > MAX_REPORT_BYTES:
        raise ScanFailed("The image scanner wrote no report, or one that is too long.")
    secrets, vulnerabilities = {}, {}
    try:
        with open(path, encoding="utf-8") as file:
            for each in map(json.loads, filter(str.strip, file)):
                if "secret" in each:
                    kind = PRIVATE_KEY if each["secret"].startswith(PRIVATE_KEY) else each["secret"]
                    where = plain(each["path"])
                    where = CONFIG_NAME if where.lstrip("/") == CONFIG_FILE else where
                    secrets[(kind, where)] = {"type": kind, "title": plain(each["title"]), "path": where}
                else:
                    found = {key: plain(value) for key, value in each.items()}
                    vulnerabilities[(found["id"], found["package"])] = found
    except (ValueError, KeyError, AttributeError, TypeError):
        raise ScanFailed("Krater can't read the image scanner's report.") from None
    if len(secrets) > MAX_FINDINGS or len(vulnerabilities) > MAX_FINDINGS:
        raise ScanFailed(f"The image scanner found more than {MAX_FINDINGS} things of one kind.")
    order = sorted(vulnerabilities.values(), key=lambda each: (not each["fixed"], each["severity"], each["id"]))
    return Findings(sorted(secrets.values(), key=lambda each: (each["type"] != PRIVATE_KEY, each["path"])), order, "")


def plain(text: str) -> str:
    """Text from an image as short plain ASCII, whatever is in it."""
    escaped = text.encode("unicode_escape").decode("ascii")
    return escaped if len(escaped) <= MAX_TEXT else escaped[: MAX_TEXT - 3] + "..."


@dataclass
class FakeScanner:
    """For tests: answers `findings`, and records what it scanned."""

    findings: Findings = field(default_factory=lambda: Findings([], [], "Fake 1"))
    fail: str | None = None
    not_ready: str | None = None
    scans: list[str] = field(default_factory=list)
    on_scan: Callable[[], None] = lambda: None

    def prepare(self, now: datetime) -> None:
        if self.not_ready:
            raise NotReady(self.not_ready)

    def scan_layers(self, folder: str, manifest: dict) -> Findings:
        for each in [manifest["config"], *manifest["layers"]]:
            assert os.path.exists(blob_path(folder, each["digest"]))
        return self._answer("layers")

    def scan_sif(self, path: str) -> Findings:
        assert os.path.exists(path)
        return self._answer("sif")

    def _answer(self, what: str) -> Findings:
        self.scans.append(what)
        self.on_scan()
        if self.fail:
            raise ScanFailed(self.fail)
        return self.findings


__all__ = ["FakeScanner", "Findings", "ScanFailed", "Scanner", "TrivyScanner", "blob_path", "lay_out", "sif_partition"]
