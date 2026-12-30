"""What the job form does while a SIF is uploaded (krater/web/static/js/sif-upload.js), in Node with a page of three
elements. The real browser and storage are in no test here."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import krater.web

SCRIPT = Path(krater.web.__file__).parent / "static" / "js" / "sif-upload.js"
#: `answers`: for "begin", "part", "complete", "state" and "delete", what each call gets in turn: a status with a body,
#: or null for no answer. The last one repeats. Prints the select's value, the option's text, the message and the calls.
HARNESS = """
const [script, answers] = [process.argv[1], JSON.parse(process.argv[2])];
const calls = [], deletes = [], said = [], options = [], chosen = [];
const element = () => ({
  classList: { toggle() {} }, on: {},
  addEventListener(name, run) { this.on[name] = run; },
});
let name = null;
const input = element(), controls = element();
const status = Object.defineProperty(element(), "textContent", { set(text) { said.push(text); } });
const select = { appendChild(option) { options.push(option); } };
const widget = {
  getAttribute: (name) => ({ "data-url": "/sifs", "data-csrf-token": "t", "data-max-bytes": "100",
    "data-select": "job-sif" })[name],
  querySelector: (role) => ({ "[data-role=file]": input, "[data-role=status]": status,
    "[data-role=controls]": controls, "[data-role=as]": answers.as && { value: answers.as } })[role],
};
globalThis.document = {
  getElementById: () => select, querySelectorAll: () => [widget], createElement: () => ({ selected: false }),
};
globalThis.window = { addEventListener() {} };
const later = setTimeout;
globalThis.setTimeout = (run) => later(run, 0);
globalThis.fetch = async (url, options) => {
  const last = url.split("/").pop();
  const what = url === "/sifs" ? "begin" : url === "/part" ? "part"
    : ["complete", "delete"].includes(last) ? last : "state";
  calls.push(what);
  if (what === "begin") name = options.body.get("name");
  if (what === "delete") deletes.push(String(options.body));
  chosen.push(optionNow() || "");
  const answer = answers[what].length > 1 ? answers[what].shift() : answers[what][0];
  if (!answer) throw new TypeError("Failed to fetch");
  return new Response(JSON.stringify(answer[1]), { status: answer[0], headers: { ETag: "e" } });
};
const optionNow = () => (options.find((each) => each.selected) || {}).value;
require(script);
input.files = [Object.assign(new Blob(["x".repeat(answers.size || 5)]), { name: "lab.sif" })];
input.on.change();
const done = () => input.disabled ? later(done, 1) : console.log(JSON.stringify({
  chosen, value: optionNow(), text: options.map((each) => each.textContent), said: said.pop(), calls, deletes, name }));
later(done, 1);
"""
BEGUN = [201, {"id": "u1", "name": "lab.sif", "state": "uploading", "part_bytes": 100, "parts": ["/part"]}]
READY = [200, {"id": "u1", "name": "lab.sif", "state": "ready", "sha256": "ab" * 32}]
FAILED = [200, {"id": "u1", "name": "lab.sif", "state": "failed", "error": "isn't a SIF"}]
DELETED = [200, {"id": "u1", "name": "lab.sif", "state": "deleted", "error": "The team deleted this file."}]
UPLOADED = [200, {"id": "u1", "name": "lab.sif", "state": "uploaded"}]
GOOD = {
    "begin": [BEGUN],
    "part": [[200, {}]],
    "complete": [UPLOADED],
    "state": [UPLOADED, READY],
    "delete": [DELETED],
}


def _run(**answers) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    command = [node, "-e", HARNESS, str(SCRIPT), json.dumps(GOOD | answers)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_file_is_chosen_from_the_start_until_it_is_ready() -> None:
    page = _run()
    assert page["chosen"] == ["not-uploaded", "u1", "u1", "u1", "u1"]
    assert (page["value"], page["text"]) == ("u1", ["lab.sif (abababababab)"])
    assert "this job uses it" in page["said"] and "delete" not in page["calls"]


@pytest.mark.parametrize(
    ("answers", "value", "said"),
    [
        ({"size": 101}, "not-uploaded", "This file is over"),
        ({"begin": [[422, {"error": "no quota"}]]}, "not-uploaded", "no quota"),
        ({"state": [FAILED]}, "u1", "Krater refused lab.sif: isn't a SIF"),
    ],
)
def test_a_refused_file_stays_chosen(answers, value, said) -> None:
    page = _run(**answers)
    assert page["value"] == value and said in page["said"] and "delete" not in page["calls"]
    assert page["text"] == ["lab.sif, not uploaded yet" if "size" in answers else "lab.sif, which isn't ready"]


@pytest.mark.parametrize("lost", [None, [502, {}]])
def test_an_upload_whose_last_answer_is_lost_goes_on(lost) -> None:
    page = _run(complete=[lost], delete=[lost, UPLOADED])
    assert page["calls"].count("complete") == 4 and page["calls"].count("delete") == 2
    assert page["deletes"] == ["unfinished=true&csrf_token=t"] * 2
    assert "this job uses it" in page["said"]


@pytest.mark.parametrize("failed", ["part", "complete"])
def test_only_an_unfinished_upload_is_deleted(failed) -> None:
    page = _run(**{failed: [None]})
    assert page["calls"][-1] == "delete" and page["value"] == "u1" and "refused" not in page["said"]
    page = _run(**{failed: [None]}, delete=[None])
    assert "keeps upload u1" in page["said"]


def test_a_file_refused_before_the_last_answer_came_says_why() -> None:
    page = _run(complete=[None, [409, {"error": "This upload has ended. Start a new one."}]], delete=[FAILED])
    assert page["said"] == "Krater refused lab.sif: isn't a SIF"


def test_the_file_can_get_another_name() -> None:
    assert _run()["name"] == "lab.sif"
    assert _run(**{"as": " tools-v2.sif "})["name"] == "tools-v2.sif"
