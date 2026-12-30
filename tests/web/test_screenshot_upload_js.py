"""What the completion form says when an image doesn't get to storage (krater/web/static/js/screenshot-upload.js), in
Node with a page of a few elements."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import krater.web

SCRIPT = Path(krater.web.__file__).parent / "static" / "js" / "screenshot-upload.js"
#: `answers`: what Krater and then the storage give, a status with a body, or null for no answer. Prints the last
#: message, then the form posted first.
HARNESS = """
const [script, answers] = [process.argv[1], JSON.parse(process.argv[2])];
const said = [], posted = [];
const element = () => ({ classList: { toggle() {} }, on: {}, addEventListener(name, run) { this.on[name] = run; } });
const input = element(), form = element(), controls = element();
const status = Object.defineProperty(element(), "textContent", { set(text) { said.push(text); } });
const widget = {
  getAttribute: (name) => ({ "data-image-widget": "primary", "data-presign-url": "/presign" })[name] || "x",
  querySelector: (role) => ({ "[data-role=file-input]": input, "[data-role=status]": status,
    "[data-role=controls]": controls, "[data-role=remove-form]": form })[role],
};
globalThis.document = { getElementById: () => null, querySelectorAll: () => [widget] };
globalThis.fetch = async (url, options) => {
  posted.push(String(options.body));
  const answer = answers.shift();
  if (!answer) throw new TypeError("Failed to fetch");
  return new Response(JSON.stringify(answer[1]), { status: answer[0] });
};
require(script);
input.files = [new File(["x"], "a.png", { type: "image/png" })];
input.on.change();
const done = () => input.disabled ? setTimeout(done, 1) : console.log(`${said.pop()}\n${posted[0]}`);
setTimeout(done, 1);
"""
PRESIGNED = [200, {"url": "https://storage.example", "fields": {}, "key": "k"}]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
@pytest.mark.parametrize(
    ("answers", "says"),
    [
        ([None], "Krater didn't answer. Check your connection and try again."),
        ([PRESIGNED, None], "The image didn't reach Krater's storage. Check your connection and try again."),
        ([PRESIGNED, [403, {}]], "Krater's storage refused the image (403). Try again."),
        ([[422, {"errors": {"screenshot": "Too many images."}}]], "Too many images."),
    ],
)
def test_a_failed_upload_says_what_to_do(answers, says) -> None:
    run = subprocess.run(
        ["node", "-e", HARNESS, str(SCRIPT), json.dumps(answers)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    message, posted = run.stdout.strip().split("\n")
    assert message == says
    assert posted == "csrf_token=x&content_type=image%2Fpng&role=primary"
