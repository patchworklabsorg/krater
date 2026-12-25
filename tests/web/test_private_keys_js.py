"""The browser's scan for private keys (krater/web/static/js/private-keys.js) finds what the portal's does, in Node, on
the texts of `tests/services/test_private_key_scan.py`."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import krater.web
from krater.services import private_keys
from tests.services import test_private_key_scan as vectors

SCRIPT = Path(krater.web.__file__).parent / "static" / "js" / "private-keys.js"
HARNESS = """
require(process.argv[1]);
let given = "";
process.stdin.on("data", (piece) => { given += piece; }).on("end", async () => {
  const { texts, files } = JSON.parse(given);
  const inFiles = [];
  for (const hex of files) inFiles.push(await kraterPrivateKeys.inFile(new Blob([Buffer.from(hex, "hex")])));
  const started = Date.now();
  const found = texts.map(kraterPrivateKeys.contains);
  console.log(JSON.stringify({ texts: found, files: inFiles, ms: Date.now() - started }));
});
"""


def _scan(texts: list[str] = (), files: list[bytes] = ()) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    given = json.dumps({"texts": list(texts), "files": [data.hex() for data in files]})
    done = subprocess.run([node, "-e", HARNESS, str(SCRIPT)], input=given, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_it_finds_every_key_that_the_portal_does() -> None:
    texts = [text for make in vectors.KEYS.values() for text in vectors._shapes(make()).values()]
    assert _scan(texts)["texts"] == [True] * len(texts)


def test_it_leaves_alone_what_the_portal_does() -> None:
    [mark] = [m for m in vectors.test_text_that_isnt_a_key.pytestmark if m.name == "parametrize"]
    texts = [text for text in mark.args[1] if text]
    # Spaces that Python and JavaScript don't agree on by themselves.
    key = vectors.private_key(form="pkcs8")
    texts += [key.replace("\n", space) for space in ("\x1c", "\x85", "\u3000", "\ufeff", "\u180e", "\u200b")]
    assert _scan(texts)["texts"] == [private_keys.contains(text) for text in texts]


def test_it_reads_a_file_as_the_cli_does() -> None:
    key = vectors.private_key()
    files = [
        key.encode(),
        b"\xff\xfe" + key.encode("utf-16-le"),
        b"\xfe\xff" + key.encode("utf-16-be"),
        b"\x80\xff\x00" + key.encode(),
        key.encode() + b" " * 1024 * 1024,  # data, not a key
        b"",
    ]
    assert _scan(files=files)["files"] == [True, True, True, True, False, False]


def test_its_time_doesnt_depend_on_what_repeats() -> None:
    texts = [start + unit * (200_000 // len(unit)) for start in vectors.STARTS for unit in vectors.UNITS]
    assert _scan(texts)["ms"] < 20_000
