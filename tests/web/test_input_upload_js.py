"""How the browser uploads inputs (krater/web/static/js/input-upload.js), in Node with a portal and a storage of a few
lines. The real browser and storage are in no test here."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import krater.web
from krater.compute import runner_api
from tests.keys import private_key

JS = Path(krater.web.__file__).parent / "static" / "js"
#: `given`: files [[path, text]], as, allowKeys, stored {name: size}, partBytes, and `answers`: for "begin", "put" and
#: "complete", statuses for the calls in turn (200 after them; 0 for no answer). `hang`: no upload ever ends.
#: `slow`: no wait before another try ever ends.
HARNESS = """
const [scan, script, given] = [process.argv[1], process.argv[2], JSON.parse(process.argv[3])];
const calls = [], saved = {}, said = [], waits = [];
const later = setTimeout;
globalThis.setTimeout = (run, ms) => { waits.push(ms); return given.slow ? 0 : later(run, 0); };
const respond = (status, body, headers) => new Response(JSON.stringify(body), { status, headers });
let putting = 0, most = 0;
globalThis.fetch = async (url, options = {}) => {
  const what = url.startsWith("/put/") ? "put" : url.split("/").pop();
  const fields = what === "put" ? null : options.body;
  calls.push(what === "begin" ? ["begin", JSON.parse(fields.get("files")).length] : what === "complete"
    ? ["complete", fields.get("name"), fields.get("upload_id"), JSON.parse(fields.get("etags"))] : [what]);
  if (fields && fields.get("csrf_token") !== "t") throw new Error("no token");
  const status = ((given.answers || {})[what] || []).shift();
  if (status === 0) throw new TypeError("Failed to fetch");
  if (status === 302) return new Response(null, { status, headers: { Location: "https://weave.example.org/" } });
  if (status && status !== 200) return respond(status, { error: "said no" }, { "Retry-After": "7" });
  if (what === "stored") return respond(200, { files: given.stored || {} });
  if (what === "complete") return respond(200, { ok: true });
  if (what === "put") {
    putting += 1; most = Math.max(most, putting);
    await new Promise((resolve, reject) => { // as `fetch` ends when its signal says so
      options.signal.addEventListener("abort", () => reject(new TypeError("aborted")));
      if (!given.hang) later(resolve, 1);
    });
    putting -= 1;
    const [, , name, part] = url.split("/").map(decodeURIComponent);
    if (options.body.type) throw new Error("a Content-Type isn't signed for");
    (saved[name] ||= [])[Number(part)] = await options.body.text();
    return new Response("", { status: 200, headers: { ETag: `"e${part}"` } });
  }
  return respond(200, { uploads: JSON.parse(fields.get("files")).map(({ name, size }) => {
    if ((given.refuse || []).includes(name)) return { name, error: "over the quota" };
    const at = (part) => `/put/${encodeURIComponent(name)}/${part}`;
    if (!given.partBytes || size <= given.partBytes) return { name, url: at(0) };
    const parts = Array.from({ length: Math.ceil(size / given.partBytes) }, (_, part) => at(part));
    return { name, upload_id: "u1", part_bytes: given.partBytes, parts };
  }) });
};
require(scan);
require(script);
const files = given.files.map(([path, text]) => Object.assign(new Blob([text], { type: "text/plain" }),
  { name: path.split("/").pop(), webkitRelativePath: path.includes("/") ? path : "" }));
const folder = files.filter((file) => file.webkitRelativePath);
kraterInputs.upload({
  url: "/inputs", token: "t", pattern: given.pattern, allowKeys: !!given.allowKeys,
  replace: !!given.replace, say: (text) => said.push(text),
  files: kraterInputs.named(files.filter((file) => !file.webkitRelativePath), folder, given.as || ""),
}).then((done) => ({ done }), (error) => ({ error: error.message })).then((end) => {
  for (const name in saved) saved[name] = saved[name].join("");
  console.log(JSON.stringify({ ...end, calls, saved, waits, most, said }));
});
"""


def _run(files, **given) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    given = {"files": files, "pattern": runner_api.NAME_RE.pattern, **given}
    command = [node, "-e", HARNESS, str(JS / "private-keys.js"), str(JS / "input-upload.js"), json.dumps(given)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _calls(page: dict) -> list[str]:
    return [call[0] for call in page["calls"]]


def test_a_folder_keeps_its_name_and_a_file_its_own() -> None:
    page = _run([["data/a.csv", "aa"], ["data/sub/b.csv", ""], ["vocab.txt", "v"]])
    assert page["saved"] == {"data/a.csv": "aa", "data/sub/b.csv": "", "vocab.txt": "v"}
    assert page["done"] == {"sent": 3, "skipped": 0, "bytes": 3}


@pytest.mark.parametrize(
    ("files", "name", "stored"),
    [
        ([["data/a.csv", "a"], ["data/sub/b.csv", "b"]], "runs/1/", ["runs/1/a.csv", "runs/1/sub/b.csv"]),
        ([["w.pt", "w"]], "/base/weights.pt", ["base/weights.pt"]),
    ],
)
def test_another_name(files, name, stored) -> None:
    assert sorted(_run(files, **{"as": name})["saved"]) == stored


def test_what_is_there_at_the_same_size_is_skipped() -> None:
    page = _run([["d/a", "aa"], ["d/b", "bb"], ["d/c", "c"]], stored={"d/a": 2, "d/b": 1})
    assert sorted(page["saved"]) == ["d/b", "d/c"] and page["done"]["skipped"] == 1
    page = _run([["d/a", "aa"]], stored={"d/a": 2})
    assert _calls(page) == ["stored"] and page["done"] == {"sent": 0, "skipped": 1, "bytes": 0}


def test_a_changed_file_of_the_same_size_can_be_sent_again() -> None:
    page = _run([["d/a", "ab"], ["d/b", "bb"]], stored={"d/a": 2, "d/b": 2}, replace=True)
    assert page["saved"] == {"d/a": "ab", "d/b": "bb"} and page["done"]["skipped"] == 0


def test_a_big_file_goes_in_parts() -> None:
    page = _run([["big", "0123456789"]], partBytes=4)
    assert page["saved"] == {"big": "0123456789"}
    assert page["calls"][-1] == ["complete", "big", "u1", ['"e0"', '"e1"', '"e2"']]


def test_a_folder_of_many_files_goes_in_batches_a_few_at_a_time() -> None:
    page = _run([[f"d/{n}", "x"] for n in range(450)])
    assert [call[1] for call in page["calls"] if call[0] == "begin"] == [200, 200, 50]
    assert len(page["saved"]) == 450 and page["most"] == 4


def test_nothing_is_sent_when_a_file_holds_a_private_key() -> None:
    files = [["d/a.csv", "a"], ["d/id_ed25519", private_key()]]
    page = _run(files)
    assert "private key in d/id_ed25519." in page["error"] and _calls(page) == ["stored"]
    assert len(_run(files, allowKeys=True)["saved"]) == 2


@pytest.mark.parametrize("name", ["d/résumé.txt", "d/a:b", "d//x", "d/../x", "d/x ", " d/x", "d/" + "x" * 600])
def test_a_name_that_krater_refuses_stops_it_before_anything_is_sent(name) -> None:
    page = _run([["d/a", "a"], [name, "b"]])
    assert "can't store" in page["error"] and page["calls"] == []


def test_an_outage_is_waited_out() -> None:
    page = _run([["a", "a"]], answers={"begin": [502, 429], "put": [0, 503]})
    assert page["saved"] == {"a": "a"} and page["done"]["sent"] == 1
    assert page["waits"] == [2000, 8000, 2000, 4000]  # after a 429, as long as it says


def test_an_address_that_ran_out_is_asked_for_again_once() -> None:
    page = _run([["a", "a"], ["b", "b"]], answers={"put": [403]})
    assert page["saved"] == {"a": "a", "b": "b"} and _calls(page).count("begin") == 2
    page = _run([["a", "a"]], answers={"put": [403, 403]})
    assert "refused the file (403)" in page["error"] and _calls(page).count("begin") == 2


def test_a_big_file_whose_addresses_ran_out_is_sent_again() -> None:
    # Several of its parts are under way when that happens, and each is refused.
    page = _run([["big", "0123456789"], ["b", "b"]], partBytes=2, answers={"put": [200, 403, 403, 403]})
    assert page["saved"] == {"big": "0123456789", "b": "b"} and _calls(page).count("begin") == 2
    assert page["done"]["sent"] == 2 and _calls(page).count("complete") == 1
    assert "100% of" in page["said"][-1] and not any("-" in text for text in page["said"])


def test_an_error_stops_what_is_under_way_and_shows_at_once() -> None:
    page = _run([[f"d/{n}", "x"] for n in range(20)], answers={"put": [400]}, hang=True)
    assert page["error"] == "The storage refused the file (400)." and page["saved"] == {}
    assert _calls(page).count("put") == 4 and page["waits"] == []


def test_an_error_ends_the_waits_of_the_others() -> None:
    page = _run([[f"d/{n}", "x"] for n in range(4)], answers={"put": [503, 503, 503, 400]}, slow=True)
    assert page["error"] == "The storage refused the file (400)." and _calls(page).count("put") == 4


def test_it_says_that_it_is_uploading_before_anything_has_arrived() -> None:
    page = _run([["big.bin", "aabbc"]], partBytes=2, answers={"put": [400, 400, 400]})
    assert page["said"][-1].startswith("Uploading: 0 of 1 file, 0%")


@pytest.mark.parametrize("what", ["stored", "begin"])
def test_signed_out(what) -> None:
    page = _run([["a", "a"]], answers={what: [302]})
    assert "You're signed out" in page["error"] and page["waits"] == []


def test_an_interruption_says_how_to_go_on() -> None:
    page = _run([[f"d/{n}", "x"] for n in range(201)], answers={"begin": [200, 0, 0, 0, 0]})
    assert "200 files of 201 arrived. Choose the same ones again" in page["error"]


@pytest.mark.parametrize("given", [{"refuse": ["a"]}, {"answers": {"begin": [422]}}])
def test_a_refusal_isnt_tried_again(given) -> None:
    page = _run([["a", "a"]], **given)
    assert ("over the quota" in page["error"] or "said no" in page["error"]) and _calls(page) == ["stored", "begin"]
