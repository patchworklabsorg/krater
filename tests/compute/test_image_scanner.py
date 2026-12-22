"""How Krater runs its image scanner (`krater.compute.image_scanner`), with a script in the place of Trivy."""

from __future__ import annotations

import json
import os
import re
from datetime import timedelta
from pathlib import Path

import pytest

from krater.compute import image_import, image_scanner
from krater.compute.image_import import ApptainerBuilder, NotReady
from krater.compute.image_room import NoRoom, TooBig
from krater.compute.image_scanner import (
    CONFIG_NAME,
    PRIVATE_KEY,
    SAMPLE_KEY,
    ScanFailed,
    TrivyScanner,
    blob_path,
    sif_layout,
)
from tests.compute.scan_tools import FIXABLE, KEY, SECRET, UNFIXABLE, Tools, layer, manifest_of, sif, tar
from tests.compute.test_scheduler import NOW

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the scans' tools and disk checks are Linux")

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


def test_trivy_gets_no_exceptions_and_a_name_that_no_image_can_know(scanner, tools, tmp_path) -> None:
    for _ in range(2):
        _scan(scanner, tmp_path, [layer(a=b"x")])
    names = [os.path.basename(each["args"][each["args"].index("--secret-config") + 1]) for each in tools.scans()]
    assert len(set(names)) == 2 and all(re.fullmatch("[0-9a-f]{32}", name) for name in names)
    assert image_scanner._RULES["skip-patterns"] == []
    assert {"tests", "examples", "vendor", "usr-dirs", "markdown"} <= set(image_scanner._RULES["disable-allow-rules"])


def test_a_config_that_is_too_big_is_never_parsed(scanner, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(image_scanner, "MAX_CONFIG_BYTES", 100)
    monkeypatch.setattr(image_scanner, "_texts", lambda *_: pytest.fail("parsed"))
    with pytest.raises(TooBig, match="config"):
        _scan(scanner, tmp_path, [layer(a=b"x")], {"config": {"Env": ["A=" + "b" * 100]}})


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_disk_that_is_short_is_no_failed_scan(scanner, tools, tmp_path, monkeypatch, when) -> None:
    tools.break_scans()
    scanner.tool.min_free_bytes = 10
    free = [(5, 9, 9)] if when == "before" else [(50, 9, 9), (50, 9, 9), (5, 9, 9)]
    monkeypatch.setattr(ApptainerBuilder, "_free", lambda _: free.pop(0) if len(free) > 1 else free[0])
    with pytest.raises(NoRoom, match="GB free"):
        _scan(scanner, tmp_path, [layer(a=b"x")])


@pytest.mark.parametrize("limit", ["floor", "most"])
@pytest.mark.parametrize("when", ["running", "ended"])
@pytest.mark.parametrize("own", [True, False])
def test_an_image_that_unpacks_without_end_is_a_failed_scan(
    scanner, tools, tmp_path, monkeypatch, own, when, limit
) -> None:
    """The disk gets short while the tool runs. It is the image's fault only if the tool has more than its share."""
    monkeypatch.setattr(image_import, "DISK_CHECK_SECONDS", 0.2)
    monkeypatch.setattr(image_scanner, "scratch_bytes", lambda size: 1 << 20)
    write = f'head -c {(3 << 20) if own else 1000} /dev/zero > "$HOME/unpacked"'
    (tools.bin / "trivy").write_text(f"#!/bin/sh\n{write}\n{'sleep 30' if when == 'running' else 'exit 1'}\n")
    free = [(100 << 20, 9, 9), (100 << 20, 9, 9), (10 << 20, 9, 9)]
    scanner.tool.min_free_bytes, scanner.tool.max_bytes = (20 << 20, None) if limit == "floor" else (0, 50 << 20)
    monkeypatch.setattr(ApptainerBuilder, "_free", lambda _: free.pop(0) if len(free) > 1 else free[0])
    with pytest.raises(ScanFailed if own else NoRoom, match="may take" if own else "GB"):
        _scan(scanner, tmp_path, [layer(a=b"x")])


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
    monkeypatch.setattr(image_scanner, "MAX_REPORT_BYTES", 10)
    with pytest.raises(ScanFailed, match="too long"):
        _report(tmp_path, json.dumps(FIXABLE))


def test_a_long_report_loses_only_what_never_blocks(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(image_scanner, "MAX_FINDINGS", 2)
    key = {"secret": "private-key", "title": "Key"}
    lines = [FIXABLE | {"id": f"CVE-{n}"} for n in range(4)] + [UNFIXABLE | {"id": f"CVE-9{n}"} for n in range(5)]
    lines += [key | {"path": f"/k{n}"} for n in range(3)]
    lines += [{"secret": "jwt-token", "title": "Token", "path": f"/t{n}"} for n in range(3)]
    found = _report(tmp_path, "\n".join(map(json.dumps, lines)))
    assert [bool(each["fixed"]) for each in found.vulnerabilities] == [True] * 4 + [False] * 2
    assert [each["type"] for each in found.secrets] == [PRIVATE_KEY] * 3 + ["jwt-token"] * 2
    assert found.left_out == 3 + 1


@pytest.mark.parametrize("turn", [1, -1])
def test_a_package_with_a_fix_and_one_without_are_both_kept(tmp_path, turn) -> None:
    """Two versions of one package, and the same version twice: whatever comes last, the one with a fix stays."""
    old, new = FIXABLE | {"installed": "1.0"}, FIXABLE | {"installed": "5.0", "fixed": ""}
    same = FIXABLE | {"installed": "1.0", "fixed": ""}
    found = _report(tmp_path, "\n".join(map(json.dumps, [old, new, same][::turn]))).vulnerabilities
    assert found == [old, new]


def test_a_key_in_a_sample_folder_is_reported_and_another_secret_isnt(tmp_path) -> None:
    paths = ["/app/tests/x", "/app/x"]
    lines = [{"secret": kind, "title": "T", "path": path} for kind in ("private-key", "jwt-token") for path in paths]
    found = _report(tmp_path, "\n".join(map(json.dumps, lines))).secrets
    assert [(each["type"], each["path"]) for each in found] == [
        (SAMPLE_KEY, "/app/tests/x"),
        (PRIVATE_KEY, "/app/x"),
        ("jwt-token", "/app/x"),
    ]


@pytest.mark.parametrize(
    ("path", "sample"),
    [
        ("/app/tests/id_rsa", True),
        ("/usr/lib/python3/dist-packages/twisted/test/server.pem", True),
        ("/opt/conda/lib/python3.12/test/certdata/keycert.pem", True),
        ("/usr/local/go/src/crypto/tls/x.go", True),
        ("/usr/share/doc/openssl/key.pem", True),
        ("/app/node_modules/agent/key.pem", True),
        ("/root/.ssh/deploy-test.pem", False),
        ("/root/.ssh/id_rsa", False),
        ("/home/me/key", False),
        ("/etc/ssh/ssh_host_rsa_key", False),
        ("/app/test.pem", False),
        ("/app/example_key", False),
        ("/app/latest/id_rsa", False),
        ("/tests", False),
        ("/app/.git/key", False),
        ("/usr/src/app/key", False),
        ("/home/test/.ssh/id_rsa", False),
        ("/test/.ssh/id_ed25519", False),
        ("/srv/docs/.gnupg/key", False),
        ("/usr/lib/node_modules/x/.ssh/id_rsa", False),
        ("/home/vendor/server.key", False),
        ("/home/me/tests/server.key", True),
        ("/usr/share/nginx/ssl/server.key", False),
        ("/usr/share/app/vendor/server.key", False),
        ("/usr/share/nginx/examples/server.key", True),
    ],
)
def test_which_paths_are_samples(path, sample) -> None:
    assert image_scanner.is_sample(path) is sample


def test_a_long_path_is_judged_before_it_is_shortened(tmp_path) -> None:
    path = f"/app/tests/{'x' * 300}/.ssh/id_rsa"
    found = _report(tmp_path, json.dumps({"secret": "private-key", "title": "Key", "path": path})).secrets
    assert found[0]["type"] == PRIVATE_KEY and len(found[0]["path"]) == image_scanner.MAX_TEXT


def test_the_extra_rules_find_encrypted_and_putty_keys_and_no_text_about_them() -> None:
    headers, putty = (re.compile(rule["regex"]) for rule in image_scanner._RULES["rules"])
    body = SECRET + SECRET
    encrypted = f"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,AB\n\n{body}\n"
    assert headers.search(encrypted) and headers.search(encrypted.replace("\n", "\\n"))
    assert headers.search(f"-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n\n{body}")
    assert putty.search(f"Private-Lines: 1\r\n{body}")
    assert not headers.search("-----BEGIN RSA PRIVATE KEY-----\nComment: how such a file starts.\n and then its text")


def test_a_scan_may_take_no_more_than_an_import(scanner, tmp_path, monkeypatch) -> None:
    shares = []
    monkeypatch.setattr(ApptainerBuilder, "run", lambda *_, share, **__: shares.append(share))
    for scanner.tool.max_bytes in (None, 5):
        with pytest.raises(ScanFailed):  # it wrote no report
            _scan(scanner, tmp_path, [layer(a=b"x")])
    assert shares[0] > 10**9 and shares[1] == 5


# -- SIF files -------------------------------------------------------------------------------------------------------


def _layout(path):
    with open(path, "rb") as file:
        return sif_layout(file, path.stat().st_size)


def test_a_sifs_file_system_is_scanned(scanner, tools, tmp_path) -> None:
    path = tmp_path / "image.sif"
    path.write_bytes(sif(tar(app__id_key=KEY, packages=b"torch")))
    found = scanner.scan_sif(str(path))
    assert [each["path"] for each in found.secrets] == ["/app/id_key"]
    assert found.vulnerabilities == [FIXABLE]
    assert os.listdir(tools.work) == [image_scanner.DB_FOLDER]


def test_what_a_sif_holds_besides_its_file_system_is_scanned(scanner, tmp_path) -> None:
    """Its definition text and its labels go to the machine too."""
    path = tmp_path / "image.sif"
    for besides in (b"Bootstrap: docker\n%environment\n" + KEY, json.dumps({"key": KEY.decode()}).encode()):
        path.write_bytes(sif(tar(a=b"x"), besides=(b"{}", besides)))
        [found] = scanner.scan_sif(str(path)).secrets
        assert (found["type"], found["path"]) == ("private-key", image_scanner.CONFIG_NAME)
        assert SECRET not in str(found)


def test_what_a_sif_holds_besides_its_file_system_has_bounds(tmp_path) -> None:
    path = tmp_path / "image.sif"
    whole = sif(b"x" * 600, besides=(b"label" * 10,))
    path.write_bytes(whole[:-1])
    with pytest.raises(ScanFailed, match="isn't one that Krater can scan"):
        _layout(path)
    path.write_bytes(sif(b"x" * 600, besides=(b"x" * (image_scanner.MAX_CONFIG_BYTES + 1),)))
    with pytest.raises(ScanFailed, match="more than 8 MB besides"):
        _layout(path)


def test_a_sif_whose_text_isnt_unicode_or_nests_without_end_is_scanned(scanner, tmp_path) -> None:
    path = tmp_path / "image.sif"
    for odd in (b'{"a":"\\ud800"}', b"\xff\x00\xfe" * 100, b"[" * 100_000, b'{"a":' * 900 + b"1" + b"}" * 900):
        path.write_bytes(sif(tar(a=b"x"), besides=(odd, KEY)))
        assert len(scanner.scan_sif(str(path)).secrets) == 1


def test_a_sif_whose_text_grows_past_the_limit_is_refused(scanner, tmp_path) -> None:
    path = tmp_path / "image.sif"
    path.write_bytes(sif(tar(a=b"x"), besides=(b"\xff" * (image_scanner.MAX_CONFIG_BYTES // 2),)))
    with pytest.raises(ScanFailed, match="more than 8 MB of text besides"):
        scanner.scan_sif(str(path))


def test_a_sif_is_read_without_a_second_copy(tmp_path) -> None:
    path = tmp_path / "image.sif"
    body = os.urandom(3 * (1 << 20) + 17)
    path.write_bytes(sif(body) + b"what follows")
    before = path.stat().st_ino
    layout = _layout(path)
    image_scanner._keep_only(str(path), layout.at, layout.size)
    assert path.read_bytes() == body and path.stat().st_ino == before


def test_more_warnings_than_krater_reads_are_no_clean_scan(scanner, tools, tmp_path, monkeypatch) -> None:
    """The first ones are all sockets, and the limit falls between two."""
    said = "WARNING: run/s: cannot pack socket\nSkipping run/s\n"
    monkeypatch.setattr(image_scanner, "_MAX_SKIPPED", len(said) * 2)
    path = tmp_path / "image.sif"
    for more, whole in (
        (said * 2, True),
        (said * 2 + "Found a file named 'a/b', skipping.\n", False),
        (said * 3, False),
    ):
        (tools.bin / "said").write_text(more)
        path.write_bytes(sif(tar(a=b"x")))
        if whole:
            scanner.scan_sif(str(path))
        else:
            with pytest.raises(ScanFailed, match="can't scan all of it"):
                scanner.scan_sif(str(path))


@pytest.mark.parametrize(
    ("said", "whole"),
    [
        ("WARNING: run/s: cannot pack socket\nSkipping run/s\n" * 2, True),
        ("Found a file named 'a/b', skipping.\n", False),
        ("WARNING: x: unknown type\nSkipping x\n", False),
        ("Skipping x\n", False),
        ("WARNING: a: cannot pack socket\nSkipping a\nFound a file named '..', skipping.\n", False),
    ],
)
def test_a_sif_that_was_read_only_in_part_is_no_clean_scan(scanner, tools, tmp_path, said, whole) -> None:
    (tools.bin / "said").write_text(said)
    path = tmp_path / "image.sif"
    path.write_bytes(sif(tar(a=b"x")))
    if whole:
        assert scanner.scan_sif(str(path)).secrets == []
    else:
        with pytest.raises(ScanFailed, match="can't scan all of it"):
            scanner.scan_sif(str(path))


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
        _layout(path)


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
