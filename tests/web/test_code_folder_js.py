"""The job form's folder of code (krater/web/static/js/code-folder.js), in Node: the files, the order and the hash that
`krater submit --code` has for the same folder."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import krater.web
from tests.cli_modules import cli_module

CLI = cli_module("code")
SCRIPT = Path(krater.web.__file__).parent / "static" / "js" / "code-folder.js"
#: Reads the folder as a browser lists it, in no order.
HARNESS = """
const fs = require("fs"), path = require("path");
require(process.argv[1]);
const top = process.argv[2], files = [];
(function walk(at) {
  for (const name of fs.readdirSync(at).reverse()) {
    const full = path.join(at, name);
    if (fs.statSync(full).isDirectory()) { walk(full); continue; }
    const file = new Blob([fs.readFileSync(full)]);
    file.webkitRelativePath = "work/" + path.relative(top, full).split(path.sep).join("/");
    files.push(file);
  }
})(top);
(async () => {
  try {
    const found = kraterCode.collect(files);
    const [digest, builds] = [await kraterCode.digest(found), await kraterCode.buildsCuda(found)];
    console.log(JSON.stringify({ files: found.map((each) => each.name), digest, builds, env: found.envFiles }));
  } catch (error) { console.log(JSON.stringify({ error: error.message })); }
})();
"""


def _read(folder: Path) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    command = [node, "-e", HARNESS, str(SCRIPT), str(folder)]
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _write(folder: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_a_folder_has_the_same_files_and_hash_as_with_the_cli(tmp_path) -> None:
    _write(
        tmp_path,
        {
            "train.py": "from torch.utils import cpp_extension\n",
            "b/z.py": "z",
            "b/a/deep.txt": "",
            "b.py": "",
            "b-c/x.py": "x",
            "a/B.py": "B",
            "a/a.py": "é",
            "a/_.py": "_",
            ".env.example": "X=1",
            ".env": "TOKEN=no",
            "a/.env.local": "TOKEN=no",
            "a/Prod.env": "TOKEN=no",
            "a/environment.py": "yes",
            "a/.envrc": "TOKEN=no",
            "a/.envrc.example": "X=1",
            "kernel.cu": "",
            "requirements.txt": "torch\n  DeepSpeed==1\nxformers2\n",
            ".git/config": "no",
            "a/__pycache__/a.pyc": "no",
            "a/b.pyc": "no",
            "venv/lib/x.py": "no",
            "b/outputs/model.pt": "no",
            "src/checkpoints.py": "yes",
        },
    )
    theirs = CLI.collect(str(tmp_path))
    ours = _read(tmp_path)
    assert ours["files"] == [rel for _, rel in theirs.files]
    assert ours["digest"] == theirs.digest
    assert ".env.example" in ours["files"] and "a/.envrc.example" in ours["files"]
    assert ours["env"] == sorted(theirs.env_files) == [".env", "a/.env.local", "a/.envrc", "a/Prod.env"]
    assert ours["builds"] == theirs.builds_cuda() and len(ours["builds"]) == 3


def test_its_limits_are_the_clis(tmp_path) -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    skipped = script[script.index("SKIP_DIRS = [") : script.index("];")]
    assert {each for each in skipped.split('"')[1::2]} == CLI.SKIP_DIRS
    assert (CLI.MAX_BYTES, CLI.MAX_FILES) == (100 * 1024 * 1024, 5000)
    assert "MAX_BYTES = 100 * 1024 * 1024" in script and "MAX_FILES = 5000" in script
    _write(tmp_path / "one", {"venv/x.py": "x"})
    assert "no files" in _read(tmp_path / "one")["error"]
    (tmp_path / "two").mkdir()
    with open(tmp_path / "two" / "data.bin", "wb") as handle:
        os.truncate(handle.fileno(), CLI.MAX_BYTES + 1)
    assert "that's data, not code" in _read(tmp_path / "two")["error"]


#: The widget, of plain objects: a folder with a key is refused, sent anyway, and then another folder is chosen.
WIDGET = """
const listen = (fields) => ({ hidden: true, value: "", files: [], textContent: "", handlers: {},
  classList: { toggle() {} }, dispatchEvent() {},
  addEventListener(what, run) { this.handlers[what] = run; }, ...fields });
const parts = Object.fromEntries(["code", "folder", "status", "keys", "clear"].map((role) => [role, listen({})]));
parts["allow-keys"] = listen({ checked: false });
const form = { elements: {}, addEventListener() {} };
const widget = { querySelector: (role) => parts[role.match(/"(.+)"/)[1]], getAttribute: () => "", closest: () => form };
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.document = { querySelectorAll: () => [widget] };
const allowed = [];
globalThis.kraterInputs = { count: (n) => `${n} files`, upload: async ({ allowKeys }) => {
  allowed.push(allowKeys);
  if (!allowKeys) throw new Error("there's a private key in it");
} };
require(process.argv[1]);
// The folder field is disabled from the start of an upload to its end, however slow the machine is.
const settle = async () => {
  while (parts.folder.disabled) await new Promise((resolve) => setTimeout(resolve, 1));
};
const choose = async (name) => {
  const file = new Blob([name]);
  file.webkitRelativePath = `${name}/a.py`;
  parts.folder.files = [file];
  parts.folder.handlers.change({ stopPropagation() {} });
  await settle();
};
(async () => {
  await choose("one");
  const shown = !parts.keys.hidden;
  parts["allow-keys"].checked = true;
  parts["allow-keys"].handlers.change({ target: parts["allow-keys"] });
  await settle();
  const after = [parts["allow-keys"].checked, parts.keys.hidden];
  parts["allow-keys"].checked = true; // even if it stayed
  await choose("two");
  console.log(JSON.stringify({ allowed, shown, after }));
})();
"""


def test_a_yes_to_a_private_key_is_for_that_folder_alone() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    done = subprocess.run([node, "-e", WIDGET, str(SCRIPT)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"allowed": [False, True, False], "shown": True, "after": [False, True]}
