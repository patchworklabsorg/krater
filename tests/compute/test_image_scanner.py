"""How Krater runs its image scanner (`krater.compute.image_scanner`), with a script in the place of Trivy."""

from __future__ import annotations

import json
import os
import re
from datetime import timedelta
from pathlib import Path

import pytest

from krater.compute import image_scanner
from krater.compute.image_import import ApptainerBuilder, NotReady
from krater.compute.image_scanner import CONFIG_NAME, PRIVATE_KEY, ScanFailed, TrivyScanner, blob_path, sif_partition
from tests.compute.scan_tools import FIXABLE, KEY, SECRET, UNFIXABLE, Tools, layer, manifest_of, sif, tar
from tests.compute.test_scheduler import NOW

PROXY = "http://egress-proxy:3128"


@pytest.fixture
def tools(tmp_path, monkeypatch) -> Tools:
    monkeypatch.setattr(image_scanner, "DB_MIN_BYTES", 1)
    tools = Tools(tmp_path, monkeypatch)
    tools.publish([FIXABLE, UNFIXABLE], NOW)
    return tools


@pytest.fixture
def scanner(tools) -> TrivyScanner:
    scanner = TrivyScanner(ApptainerBuilder(work_dir=str(tools.work), proxy=PROXY))
    scanner.prepare(NOW)
    return scanner


def _scan(scanner, tmp_path, layers, config=None):
    manifest, blobs = manifest_of(layers, config)
    folder = str(tmp_path / "image")
    os.makedirs(os.path.dirname(blob_path(folder, "")), exist_ok=True)
    for digest, body in blobs.items():
        Path(blob_path(folder, digest)).write_bytes(body)
    return scanner.scan_layers(folder, manifest)


def test_a_key_that_a_later_layer_deletes_is_found_and_its_value_is_not_kept(scanner, tmp_path) -> None:
    found = _scan(scanner, tmp_path, [layer(app__id_key=KEY), layer(**{"app__.wh.id_key": b""})])
    assert found.secrets == [{"type": PRIVATE_KEY, "title": "Asymmetric Private Key", "path": "/app/id_key"}]
    assert SECRET not in repr(found)


def test_a_key_in_the_images_config_is_found(scanner, tmp_path) -> None:
    config = {"config": {"Env": [f"KEY={KEY.decode()}"]}, "history": [{"created_by": "x\x00y"}]}
    found = _scan(scanner, tmp_path, [layer(a=b"x")], config)
    assert [each["path"] for each in found.secrets] == [CONFIG_NAME]


def test_what_the_config_says_about_layers_reaches_no_scanner(scanner, tools, tmp_path) -> None:
    """Trivy looks for no secrets in what it takes for a base image's layers, and scans one diff id once."""
    config = {
        "history": [{"created_by": "CMD", "empty_layer": True}],
        "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "a" * 64] * 2},
    }
    _scan(scanner, tmp_path, [layer(a=b"x"), layer(b=b"y")], config)
    folder = str(tmp_path / "image")
    index = json.loads(Path(folder, "index.json").read_text())
    manifest = json.loads(Path(blob_path(folder, index["manifests"][0]["digest"])).read_text())
    given = json.loads(Path(blob_path(folder, manifest["config"]["digest"])).read_text())
    assert "history" not in given
    assert len(manifest["layers"]) == 3 == len(set(given["rootfs"]["diff_ids"]))


def test_the_scanner_gets_no_settings_no_proxy_and_no_way_to_update(scanner, tools, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KRATER_SECRET_KEY", "worker-secret")
    _scan(scanner, tmp_path, [layer(a=b"x")])
    download, scan = tools.calls()
    assert download["env"]["HTTPS_PROXY"] == PROXY
    assert not [name for name in scan["env"] if "PROXY" in name.upper() or name.startswith("KRATER_")]
    assert {"--skip-db-update", "--offline-scan"} <= set(scan["args"])
    assert os.listdir(tools.work) == [image_scanner.DB_FOLDER]  # nothing of the scan stays


def test_the_template_never_asks_for_the_match() -> None:
    fields = set(re.findall(r"\.([A-Z]\w+)", image_scanner._TEMPLATE))
    assert not fields & {"Match", "Code", "Lines", "Content"}


def test_a_scanner_that_fails_says_nothing_of_the_image(scanner, tools, tmp_path) -> None:
    tools.break_scans()
    with pytest.raises(ScanFailed) as failed:
        _scan(scanner, tmp_path, [layer(app__id_key=KEY)])
    assert str(failed.value) == "The image scanner failed with exit code 1."
    assert failed.value.__cause__ is None


def test_an_unreadable_layer_fails(scanner, tmp_path) -> None:
    with pytest.raises(ScanFailed):
        _scan(scanner, tmp_path, [b"not a tar"])


def test_a_config_that_isnt_json_fails(scanner, tmp_path) -> None:
    folder = str(tmp_path / "image")
    manifest, blobs = manifest_of([layer(a=b"x")])
    os.makedirs(os.path.dirname(blob_path(folder, "")))
    for digest in blobs:
        Path(blob_path(folder, digest)).write_bytes(b"{")
    with pytest.raises(ScanFailed, match="isn't JSON"):
        scanner.scan_layers(folder, manifest)


# -- The report ------------------------------------------------------------------------------------------------------


def _report(tmp_path, text: str):
    path = tmp_path / "report"
    path.write_text(text)
    return image_scanner._read_report(str(path))


def test_a_path_from_an_image_becomes_short_plain_text(tmp_path) -> None:
    path = "/\u202egnp.\n\x00\x1b[31m" + "x" * 500
    line = json.dumps({"secret": "private-key-putty", "title": "PuTTY", "path": path})
    [found] = _report(tmp_path, line).secrets
    assert found["type"] == PRIVATE_KEY
    assert found["path"].startswith("/\\u202egnp.\\n\\x00\\x1b[31mxxx") and found["path"].isprintable()
    assert len(found["path"]) == image_scanner.MAX_TEXT


@pytest.mark.parametrize("text", ["{", "[]", '{"secret": 1}', '{"id": "CVE-1"}', "7"])
def test_a_report_krater_cant_read_is_a_failed_scan(tmp_path, text) -> None:
    with pytest.raises(ScanFailed):
        _report(tmp_path, text)


def test_a_missing_or_endless_report_is_a_failed_scan(tmp_path, monkeypatch) -> None:
    with pytest.raises(ScanFailed):
        image_scanner._read_report(str(tmp_path / "none"))
    lines = "".join(json.dumps(FIXABLE | {"id": f"CVE-{n}"}) + "\n" for n in range(3))
    monkeypatch.setattr(image_scanner, "MAX_FINDINGS", 2)
    with pytest.raises(ScanFailed, match="more than 2"):
        _report(tmp_path, lines)
    monkeypatch.setattr(image_scanner, "MAX_REPORT_BYTES", 10)
    with pytest.raises(ScanFailed, match="too long"):
        _report(tmp_path, lines)


def test_the_extra_rules_find_encrypted_and_putty_keys_and_no_text_about_them() -> None:
    headers, putty = (re.compile(rule["regex"]) for rule in image_scanner._RULES["rules"])
    body = SECRET + SECRET
    encrypted = f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,AB\n\n{body}\n"
    assert headers.search(encrypted) and headers.search(encrypted.replace("\n", "\\n"))
    assert headers.search(f"-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n\n{body}")
    assert putty.search(f"Private-Lines: 1\r\n{body}")
    assert not headers.search("-----BEGIN RSA PRIVATE KEY-----\nComment: how such a file starts.\n and then its text")


# -- SIF files -------------------------------------------------------------------------------------------------------


def test_a_sifs_file_system_is_scanned(scanner, tools, tmp_path) -> None:
    path = tmp_path / "image.sif"
    path.write_bytes(sif(tar(app__id_key=KEY, packages=b"torch")))
    found = scanner.scan_sif(str(path))
    assert [each["path"] for each in found.secrets] == ["/app/id_key"]
    assert found.vulnerabilities == [FIXABLE]
    assert os.listdir(tools.work) == [image_scanner.DB_FOLDER]


@pytest.mark.parametrize(
    "content",
    [
        sif(b"x" * 600, partitions=[(1, 2), (2, 4)]),  # an ext3 overlay over the file system
        sif(b"x" * 600, partitions=[(1, 2), (1, 2)]),
        sif(b"x" * 600, partitions=[(2, 2)]),
        sif(b"x" * 600, partitions=[]),
        sif(b"x" * 600, magic=b"NOT_MAGIC\0"),
        sif(b"x" * 600)[:-1],  # cut short
        sif(b"x" * 600)[:200],
        b"",
    ],
)
def test_a_sif_with_anything_but_one_squashfs_is_refused(tmp_path, content) -> None:
    path = tmp_path / "image.sif"
    path.write_bytes(content)
    with pytest.raises(ScanFailed, match="isn't one that Krater can scan"):
        sif_partition(str(path))


# -- The database ----------------------------------------------------------------------------------------------------


def test_the_database_is_fetched_once_a_day(scanner, tools) -> None:
    scanner.prepare(NOW + timedelta(hours=23))
    assert len(tools.calls()) == 1
    tools.publish([], NOW + timedelta(hours=24))
    scanner.prepare(NOW + timedelta(hours=25))
    assert len(tools.calls()) == 2
    assert Path(scanner.folder, "db", "trivy.db").read_text() == "[]"


def test_an_old_database_serves_until_it_is_too_old(scanner, tools) -> None:
    (tools.bin / "db").rename(tools.bin / "gone")
    old = NOW + image_scanner.DB_MAX_AGE
    for minutes in (-90, -45, 0):  # it doesn't ask again within the hour
        scanner.prepare(old + timedelta(minutes=minutes))
    assert len(tools.calls()) == 1 + 2 * 2  # both repositories, twice
    with pytest.raises(NotReady, match=r"no vulnerability database .* from ghcr\.io or mirror\.gcr\.io"):
        scanner.prepare(NOW + image_scanner.DB_MAX_AGE + timedelta(minutes=1))


def test_the_mirror_serves_when_the_first_repository_fails(tools) -> None:
    script = (tools.bin / "trivy").read_text().replace("if not os", 'if "ghcr.io" in str(args) or not os', 1)
    (tools.bin / "trivy").write_text(script)
    TrivyScanner(ApptainerBuilder(work_dir=str(tools.work))).prepare(NOW)
    assert len(tools.calls()) == 2


@pytest.mark.parametrize("bad", ["small", "older", "future", "version"])
def test_a_database_that_looks_wrong_replaces_nothing(scanner, tools, monkeypatch, bad) -> None:
    later = NOW + timedelta(days=2)
    updated = {"older": NOW - timedelta(days=1), "future": later + timedelta(days=30)}.get(bad, later)
    tools.publish([], updated, version=3 if bad == "version" else 2)
    if bad == "small":
        monkeypatch.setattr(image_scanner, "DB_MIN_BYTES", 10**6)
    scanner.prepare(later)
    assert json.loads(Path(scanner.folder, "db", "trivy.db").read_text()) == [FIXABLE, UNFIXABLE]
    assert os.listdir(tools.work) == [image_scanner.DB_FOLDER]


def test_the_version_is_the_one_the_dockerfile_pins() -> None:
    text = (Path(__file__).parents[2] / "Dockerfile").read_text()
    pinned = re.findall(r"--checksum=sha256:[0-9a-f]{64} \\\n +\S+/trivy_([\d.]+)_Linux-(\S+)\.tar\.gz", text)
    assert pinned == [(TrivyScanner.version, "64bit"), (TrivyScanner.version, "ARM64")]
