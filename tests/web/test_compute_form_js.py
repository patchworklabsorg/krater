"""What the job form's scripts do as its choices change (krater/web/static/js/compute-form.js and job-steps.js), in
Node: on the real page, with the few parts of a browser's page that they use."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import krater.web
from krater.config import get_settings
from krater.models import PartnerMachine
from krater.services import provider_settings
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB
from tests.web.conftest import actor_for

SCRIPTS = Path(krater.web.__file__).parent / "static" / "js"
VOID = {"input", "br", "hr", "img", "link", "meta", "source", "path"}
#: argv: the scripts, the page as nested [tag, attributes, children], and the steps: a field's name with the value to
#: choose or type. Prints after each step which choices are on, and what the summary says.
HARNESS = r"""
const read = (path) => JSON.parse(require("fs").readFileSync(path, "utf8"));
const [scripts, tree, steps] = process.argv.slice(2).map(read);
const one = (text) => {
  const [, tag, rest] = text.trim().match(/^([a-z]*)(.*)$/);
  const parts = [...rest.matchAll(/\[([\w-]+)(?:="([^"]*)")?\]|:checked|:not\(([^)]*)\)|\.([\w-]+)/g)];
  return (el) => (!tag || el.tag === tag) && parts.every(([all, name, value, not, cls]) =>
    all === ":checked" ? el.checked : not ? !one(not)(el) : cls ? el.className.split(" ").includes(cls)
      : el.hasAttribute(name) && (value === undefined || el.getAttribute(name) === value));
};
const matcher = (selector) => {
  const any = selector.split(",").map((each) => each.trim().split(" ").map(one));
  return (el) => any.some((path) => {
    if (!path[path.length - 1](el)) return false;
    let up = el.parentNode;
    return path.slice(0, -1).reverse().every((fits) => {
      while (up && !fits(up)) up = up.parentNode;
      return up;
    });
  });
};
class Element {
  constructor(tag, attributes = {}, children = []) {
    Object.assign(this, { tag, tagName: tag.toUpperCase(), attributes: { ...attributes }, on: {}, childNodes: [] });
    this.isChecked = "checked" in attributes;
    for (const name of ["disabled", "selected"]) this[name] = name in attributes;
    for (const child of children) this.appendChild(typeof child === "string" ? child : new Element(...child));
    this.style = {}; this.classList = { toggle() {} };
    const data = (name) => "data-" + name.replace(/[A-Z]/g, (up) => "-" + up.toLowerCase());
    this.dataset = new Proxy({}, { get: (_, name) => this.attributes[data(name)] });
    if (tag !== "select" && tag !== "form") this.value = tag === "textarea" ? this.textContent : attributes.value || "";
  }
  dispatchEvent(event) { (this.on[event.type] || []).forEach((run) => run(event)); }
  get checked() { return this.isChecked; }
  set checked(yes) {
    if (yes && this.type === "radio") {
      this.closest("form").querySelectorAll(`[name="${this.name}"]`).forEach((each) => { each.isChecked = false; });
    }
    this.isChecked = yes;
  }
  get hidden() { return "hidden" in this.attributes; }
  set hidden(yes) { if (yes) this.attributes.hidden = ""; else delete this.attributes.hidden; }
  get className() { return this.attributes.class || ""; }
  set className(text) { this.attributes.class = text; }
  get name() { return this.attributes.name || ""; }
  get type() { return this.attributes.type || this.tag; }
  set type(text) { this.attributes.type = text; }
  get id() { return this.attributes.id || ""; }
  set id(text) { this.attributes.id = text; }
  getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
  setAttribute(name, text) { this.attributes[name] = text; }
  removeAttribute(name) { delete this.attributes[name]; }
  hasAttribute(name) { return name in this.attributes; }
  get firstChild() { return this.childNodes[0]; }
  get textContent() { return this.childNodes.map((each) => each.textContent ?? each).join(""); }
  set textContent(text) { this.childNodes = text ? [text] : []; }
  insertBefore(child, before) {
    if (child instanceof Element) child.parentNode = this;
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
  }
  appendChild(child) { this.insertBefore(child); }
  *all() { for (const each of this.childNodes) if (each instanceof Element) { yield each; yield* each.all(); } }
  querySelectorAll(selector) { return [...this.all()].filter(matcher(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { let el = this; while (el && !matcher(selector)(el)) el = el.parentNode; return el || null; }
  addEventListener(name, run) { (this.on[name] = this.on[name] || []).push(run); }
  get options() { return this.querySelectorAll("option"); }
  get selectedIndex() { return Math.max(0, this.options.findIndex((each) => each.selected)); }
  set selectedIndex(at) { this.options.forEach((each, index) => { each.selected = index === at; }); }
  get value() { return this.options[this.selectedIndex].value; }
  set value(text) { Object.defineProperty(this, "value", { value: text, writable: true }); }
  get elements() {
    return new Proxy({}, { get: (_, name) => {
      const named = this.querySelectorAll(`[name="${String(name)}"]`);
      if (named.length < 2) return named[0];
      // As a browser's RadioNodeList: the ticked one's value, disabled or not.
      return { value: (named.find((each) => each.type === "radio" && each.checked) || { value: "" }).value };
    } });
  }
}
const page = new Element("html", {}, tree);
globalThis.document = Object.assign(page, { readyState: "complete", createElement: (tag) => new Element(tag) });
globalThis.window = { addEventListener() {}, localStorage: { getItem: () => null } };
scripts.forEach((script) => require(script));
const form = page.querySelector("form[data-providers]");
const now = () => Object.assign(Object.fromEntries(["provider", "kind", "machine", "order"].map((name) => {
  const el = form.querySelectorAll(`[name="${name}"]`).find((each) => each.checked);
  return [name, el && !el.disabled ? el.value : null];
})), {
  gpu: form.querySelectorAll('[name="gpu"]').filter((el) => el.checked && !el.disabled).map((el) => el.value),
  times: form.querySelectorAll("[data-minutes-of]").map((el) => (el.hidden ? null : el.textContent)),
  summary: form.querySelector('[data-role="job-summary"]').childNodes.map((each) => each.textContent).join(" | "),
});
const said = [];
for (const [name, value] of steps) {
  const fields = form.querySelectorAll(`[name="${name}"]`);
  const el = fields.length > 1 ? fields.find((each) => each.value === value) : fields[0];
  if (el.disabled || el.closest("[hidden]")) throw new Error(`${name} ${value} isn't on the page now`);
  if (el.type === "radio") el.checked = true;
  else if (el.type === "checkbox") el.checked = !el.checked;
  else el.value = value;
  form.on.change.forEach((run) => run({ target: el }));
  said.push(now());
}
console.log(JSON.stringify(said));
"""


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.root: list = []
        self.open: list = [("", self.root)]

    def handle_starttag(self, tag, attrs) -> None:
        node = [tag, {name: value or "" for name, value in attrs}, []]
        self.open[-1][1].append(node)
        if tag not in VOID:
            self.open.append((tag, node[2]))

    def handle_endtag(self, tag) -> None:
        if tag in [each for each, _ in self.open]:
            while self.open.pop()[0] != tag:
                pass

    def handle_data(self, data) -> None:
        self.open[-1][1].append(data)


@pytest.fixture
def after(client: TestClient, login_as, approved_project, db_session, monkeypatch, tmp_path):
    """The form after each of these steps, for a project that may use every provider. The partner has one GPU model."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("no Node here")
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda", "azure", "partner"])
    project = approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))
    every = ["vast", "lambda", "azure", "partner"]
    provider_settings.set_allowed(db_session, actor_for(login_as(ADMIN_SUB)), project, every, reason="All.")
    now = datetime.now(UTC)
    machine = {"site_code": "PTN-4821", "machine_key": "m-1", "gpu_name": "RTX 3090", "num_gpus": 2}
    db_session.add(PartnerMachine(**machine, first_seen_at=now, last_seen_at=now))
    db_session.flush()
    login_as(MEMBER_SUB)

    def run(*steps: tuple[str, str], query: str = "") -> list[dict]:
        tree = _Tree()
        # Filled in, the form opens at its summary.
        page = client.get(f"/projects/{project.id}/compute/new{query}").text
        tree.feed(page.replace(" data-steps ", ' data-steps data-start="last" '))
        paths = []
        for name, content in (
            ("scripts", [str(SCRIPTS / "compute-form.js"), str(SCRIPTS / "job-steps.js")]),
            ("tree", tree.root),
            ("steps", steps),
        ):
            paths.append(tmp_path / f"{name}.json")
            paths[-1].write_text(json.dumps(content), encoding="utf-8")
        (tmp_path / "harness.js").write_text(HARNESS, encoding="utf-8")
        command = [node, str(tmp_path / "harness.js"), *map(str, paths)]
        done = subprocess.run(command, capture_output=True, text=True, timeout=30, encoding="utf-8")
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def _machines(pages: list[dict]) -> list[str | None]:
    return [page["machine"] for page in pages]


def test_leaving_a_provider_with_no_gpus_goes_back_to_gpus(after) -> None:
    pages = after(("provider", "azure"), ("provider", "lambda"), ("provider", "vast"))
    # Vast has no CPU-only machines, so its form asks for none and sends no choice.
    assert _machines(pages) == ["cpu", "gpu", None]
    assert "CPU cores" in pages[0]["summary"]
    assert "CPU cores" not in pages[1]["summary"] and "CPU cores" not in pages[2]["summary"]


def test_a_choice_of_cpu_only_comes_back_with_a_provider_that_has_it(after) -> None:
    pages = after(
        ("provider", "lambda"), ("machine", "cpu"), ("provider", "vast"), ("provider", "azure"), ("provider", "lambda")
    )
    assert _machines(pages) == ["gpu", "cpu", None, "cpu", "cpu"]
    assert "CPU cores" not in pages[2]["summary"]


def test_a_box_and_the_gpus_come_back_after_a_look_at_partner_compute(after) -> None:
    pages = after(("kind", "box"), ("provider", "partner"), ("provider", "vast"))
    assert [page["kind"] for page in pages] == ["box", "job", "box"]
    # The partner's only model is ticked for the member, and not left on for Vast.
    assert [page["gpu"] for page in pages] == [[], ["RTX 3090"], []]


def test_the_summary_says_the_price_that_the_form_shows(after) -> None:
    """Azure and Lambda take one price, whatever order was chosen for Vast."""
    steps = [("order", "range"), ("target", "0.10"), ("max", "0.30"), ("provider", "lambda"), ("limit", "0.55")]
    pages = after(*steps)
    assert "from $0.10, never more than $0.30 per hour" in pages[2]["summary"]
    assert "at most $0.55 per hour" in pages[-1]["summary"]


def test_the_summary_says_the_most_that_it_can_cost(after) -> None:
    steps = [("limit", "0.5"), ("max_runtime_minutes", "600"), ("copies", "3"), ("max_spend", "2"), ("kind", "box")]
    said = [page["summary"] for page in after(*steps)]
    assert "at most $0.50 per hour" in said[0]
    assert "Costs at most | $5.00, and data transfer on top" in said[1]
    assert "Costs at most | $15.00 for all of them, and" in said[2] and "$6.00 for all of them" in said[3]
    assert "Costs at most" not in said[4]


def test_a_time_in_minutes_says_what_it_comes_to(after) -> None:
    typed = ("600", "60", "1500", "10080", "90.5", "soon")
    pages = after(*[("max_runtime_minutes", each) for each in typed])
    assert [page["times"][1] for page in pages] == ["That's 10 h.", None, "That's 1 d 1 h.", "That's 7 d.", None, None]
    assert {page["times"][0] for page in pages} == {"That's 12 h."}  # the wait, as the form gives it


def test_the_summary_says_whose_checkpoints_it_starts_from_and_not_for_a_box(after) -> None:
    pages = after(("checkpoints_from", "0f8fad5b"), ("kind", "box"))
    assert "Starts from | the checkpoints of job 0f8fad5b" in pages[0]["summary"]
    assert "Starts from" not in pages[1]["summary"]


def test_the_summary_counts_the_jobs_that_the_server_queues(after) -> None:
    pages = after(("sweep", 'X="abc"'), ("sweep", "X=null"), ("sweep", 'X=["a,b", "c"]\nN=1,2,3'), ("copies", "2"))
    assert "Queues" not in pages[0]["summary"] and "Queues" not in pages[1]["summary"]
    assert "6 jobs" in pages[2]["summary"] and "12 jobs" in pages[3]["summary"]
