"""The ZIP file that the browser puts together (krater/web/static/js/download-all.js), made in Node and opened with
Python's `zipfile`."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path

import pytest

import krater.web

SCRIPT = Path(krater.web.__file__).parent / "static" / "js" / "download-all.js"
#: `given`: files as the server lists them, with the `text` that the storage has; `to`, "file" or "memory"; `answers`,
#: by path, for its downloads in turn: a status, 0 for no answer, "cut" for one that breaks half-way; `fake`, by path,
#: a size to say that the file has, with only zeros in it (not kept). A small file's first answer is for the try
#: ahead of its turn, after which it has all its tries.
HARNESS = """
const fs = require("fs");
const [script, target, given] = [process.argv[1], process.argv[2], JSON.parse(process.argv[3])];
require(script);
const later = setTimeout;
globalThis.setTimeout = (run) => later(run, 0);
let refreshed = 0, asking = 0, most = 0;
globalThis.fetch = async (url) => {
  asking += 1; most = Math.max(most, asking);
  await new Promise((resolve) => later(resolve, 0));
  asking -= 1;
  const [path, turn] = url.split("?");
  const file = given.files.find((each) => each.path === path);
  const answer = ((given.answers || {})[path] || []).shift();
  if (answer === 0) throw new TypeError("Failed to fetch");
  if (typeof answer === "number") return new Response("no", { status: answer });
  if (given.needsRefresh && Number(turn) < 1) return new Response("no", { status: 403 });
  const bytes = Buffer.from(file.text, "utf-8");
  return new Response(new ReadableStream({ start(control) {
    if (answer === "cut") { control.enqueue(bytes.subarray(0, 3)); control.error(new TypeError("cut")); return; }
    for (let at = 0; at < bytes.length; at += 4) control.enqueue(new Uint8Array(bytes.subarray(at, at + 4)));
    control.close();
  } }));
};
const listed = () => given.files.map(({ text, ...each }) => ({ ...each, url: `${each.path}?${refreshed}` }));
let out, aborted = false, saved = null;
if (given.to === "file") {
  const handle = fs.openSync(target, "w");
  out = kraterZip.intoFile({
    write: async ({ position, data }) => { fs.writeSync(handle, data, 0, data.length, position); },
    truncate: async (size) => fs.ftruncateSync(handle, size),
    close: async () => fs.closeSync(handle),
    abort: async () => { aborted = true; },
  });
} else out = kraterZip.intoMemory((blob) => { saved = blob; });
kraterZip.zip({
  files: listed(), top: "job-1", out, progress() {}, refresh: async () => {
    refreshed += 1;
    if (refreshed <= (given.noList || 0)) throw new TypeError("Failed to fetch");
    return listed();
  },
}).then(async (done) => {
  if (saved) fs.writeFileSync(target, Buffer.from(await saved.arrayBuffer()));
  console.log(JSON.stringify({ done, refreshed, most }));
}, (error) => console.log(JSON.stringify({ error: error.message, aborted, saved: !!saved })));
"""


def _file(path: str, text: str = "", **more) -> dict:
    return {"path": path, "type": "file", "size": len(text.encode()), "text": text, **more}


def _zip(target: Path, files: list[dict], **given) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    command = [node, "-e", HARNESS, str(SCRIPT), str(target), json.dumps({"files": files, **given})]
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("to", ["file", "memory"])
def test_a_zip_with_everything(tmp_path, to) -> None:
    when = datetime(2026, 5, 6, 7, 8, 10).timestamp()
    files = [
        _file("outputs/model.pt", "0123456789", mtime=when),
        _file("outputs/empty"),
        _file("logs/attempt-1.log", "héllo\n"),
        _file("outputs/ünïcode.txt", "u"),
    ]
    answers = {"outputs/model.pt": ["cut", "cut", 0, 503], "outputs/empty": [500, 500]}

    page = _zip(tmp_path / "a.zip", files, to=to, answers=answers)

    assert page["done"] == {"files": 4, "bytes": 18, "left": 0}
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        assert archive.testzip() is None
        assert {name: archive.read(name).decode() for name in archive.namelist()} == {
            f"job-1/{each['path']}": each["text"] for each in files
        }
        assert archive.getinfo("job-1/outputs/model.pt").date_time == (2026, 5, 6, 7, 8, 10)


def test_a_workspaces_folders_modes_and_symlinks(tmp_path) -> None:
    entries = [
        {"path": "bin/latest", "type": "link", "target": "run.sh"},
        _file("bin/run.sh", "#!/bin/sh\n", mode=0o100755),
        {"path": "empty", "type": "dir", "mode": 0o40700},
        _file("../escape", "x"),
        _file("/etc/passwd", "x"),
        _file("a\\b", "x"),
        {"path": "out", "type": "link", "target": "/tmp"},
        _file("out/through-the-link", "x"),
    ]
    page = _zip(tmp_path / "w.zip", entries, to="file")

    assert page["done"]["files"] == 1 and page["done"]["left"] == 4
    with zipfile.ZipFile(tmp_path / "w.zip") as archive:
        modes = {each.filename: each.external_attr >> 16 for each in archive.infolist()}
        assert modes == {
            "job-1/empty/": stat.S_IFDIR | 0o700,
            "job-1/bin/run.sh": stat.S_IFREG | 0o755,
            "job-1/bin/latest": stat.S_IFLNK | 0o777,
            "job-1/out": stat.S_IFLNK | 0o777,
        }
        assert archive.read("job-1/bin/latest") == b"run.sh" and archive.testzip() is None


def test_addresses_that_ran_out_are_asked_for_again(tmp_path) -> None:
    page = _zip(tmp_path / "a.zip", [_file("a", "a"), _file("b", "b")], to="file", needsRefresh=True)
    assert page["done"]["files"] == 2 and page["refreshed"] == 1


def test_a_break_right_after_the_addresses_ran_out_is_waited_out(tmp_path) -> None:
    answers = {"b": [403, 403, 0, "cut", 403, 503]}
    page = _zip(tmp_path / "a.zip", [_file("a", "a"), _file("b", "bbbb")], to="file", answers=answers)
    assert page["done"]["files"] == 2 and page["refreshed"] == 2
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        assert archive.read("job-1/b") == b"bbbb" and archive.testzip() is None


def test_a_break_while_new_addresses_are_asked_for_is_waited_out(tmp_path) -> None:
    page = _zip(tmp_path / "a.zip", [_file("a", "a")], to="file", answers={"a": [403, 403]}, noList=3)
    assert page["done"]["files"] == 1 and page["refreshed"] == 4
    assert _zip(tmp_path / "a.zip", [_file("a", "a")], to="file", answers={"a": [403, 403]}, noList=9)["error"]


@pytest.mark.parametrize("to", ["file", "memory"])
@pytest.mark.parametrize("answers", [[404, 404], [0, 0, 0, 0, 0], [403, 403, 403]])
def test_a_file_that_cant_be_had_leaves_no_zip(tmp_path, answers, to) -> None:
    page = _zip(tmp_path / "a.zip", [_file("a", "a"), _file("b", "b")], to=to, answers={"b": answers})
    assert page["error"] and not page["saved"] and page["aborted"] is (to == "file")


def test_small_files_are_fetched_some_at_a_time_and_big_ones_alone(tmp_path) -> None:
    small = [_file(f"s{n:03}", f"text {n}") for n in range(100)]
    page = _zip(tmp_path / "a.zip", small, to="file", answers={"s050": [503, 503]})
    assert page["done"]["files"] == 100 and page["most"] == 16
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        assert archive.testzip() is None
        assert [archive.read(f"job-1/s{n:03}").decode() for n in range(100)] == [each["text"] for each in small]

    big = [{**_file(f"b{n}", "xyz"), "size": 2 * 1024**2} for n in range(5)]
    page = _zip(tmp_path / "b.zip", big, to="memory")
    assert page["done"]["files"] == 5 and page["most"] == 1


def test_more_files_than_the_old_format_counts(tmp_path) -> None:
    entries = [{"path": f"d{n}", "type": "dir"} for n in range(66_000)]
    _zip_from_file(tmp_path, entries)
    with zipfile.ZipFile(tmp_path / "many.zip") as archive:
        assert len(archive.infolist()) == 66_000


def test_a_file_over_4_gb_has_the_fields_for_it(tmp_path) -> None:
    # Listed as that big, so that the fields are there; what comes is small, and the ZIP says so.
    big = {**_file("big", "small now"), "size": 5 * 1024**3}
    page = _zip(tmp_path / "a.zip", [big, _file("next", "x")], to="file")
    assert page["done"]["files"] == 2
    raw = (tmp_path / "a.zip").read_bytes()
    assert raw[18:26] == b"\xff" * 8 and raw[4:6] == b"\x2d\x00"
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        assert archive.read("job-1/big") == b"small now" and archive.read("job-1/next") == b"x"


def _zip_from_file(tmp_path: Path, entries: list[dict]) -> None:
    """As `_zip`, for a list that is too long for a command line."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    (tmp_path / "given.json").write_text(json.dumps({"files": entries, "to": "memory"}), encoding="utf-8")
    harness = HARNESS.replace("JSON.parse(process.argv[3])", 'JSON.parse(fs.readFileSync(process.argv[3], "utf-8"))')
    command = [node, "-e", harness, str(SCRIPT), str(tmp_path / "many.zip"), str(tmp_path / "given.json")]
    done = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and "error" not in done.stdout, done.stderr + done.stdout
