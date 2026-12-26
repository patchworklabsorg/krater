"""What jobs left, without a terminal: jobs side by side, everything as one ZIP, earlier attempts and each machine's
output."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from krater.models import ComputeJob, ComputeJobKind, ComputeJobState
from krater.services import compute_files, job_compare
from krater.storage import FakeObjectStore, StorageError
from tests.cli_modules import cli_module
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB
from tests.web.conftest import actor_for
from tests.web.test_clusters_web import cluster, off, on  # noqa: F401
from tests.web.test_workspaces_web import _box, _saved, compute_on, project  # noqa: F401

CLI = cli_module("main")


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    fake = FakeObjectStore()
    for module in ("compute", "job_tools"):
        monkeypatch.setattr(f"krater.web.routers.{module}.get_compute_store", lambda: fake)
    return fake


@pytest.fixture
def queue(db_session, project, login_as):  # noqa: F811
    def _queue(name: str) -> ComputeJob:
        member = login_as(MEMBER_SUB)
        return _box(db_session, project, member, name=name, kind=ComputeJobKind.JOB, command="python train.py")

    return _queue


def _put(store: FakeObjectStore, job: ComputeJob, name: str, content: bytes | str) -> None:
    raw = content if isinstance(content, bytes) else content.encode()
    key = f"projects/{job.project_id}/jobs/{job.id}/{name}"
    store.put(key, content_type="", size_bytes=len(raw), content=raw)


def _rows(page: str) -> dict[str, list[str]]:
    """The compare table: a row's name, and what each job has there."""
    table = page.split('id="table"')[1].split("</table>")[0]
    text = lambda html: re.sub(r"<[^>]+>", "", html).strip()  # noqa: E731
    return {
        text(row.split("</th>")[0]): [text(each) for each in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        for row in table.split("<tbody>")[1].split("<tr>")[1:]
    }


def test_a_sweep_side_by_side(client: TestClient, project, queue, store) -> None:  # noqa: F811
    jobs = {number: queue(f"lr-{number}") for number in (0, 10, 2)}
    queue("other")
    _put(store, jobs[0], "outputs/metrics.json", json.dumps({"loss": 0.123456789, "eval": {"acc": 1}, "tags": ["a"]}))
    _put(store, jobs[2], "outputs/metrics.json", json.dumps({"loss": 2, "note": "<b>x</b>" + "y" * 50}))
    base = f"/projects/{project.id}/compute/compare"

    chooser = client.get(base).text
    page = client.get(f"{base}?sweep=lr").text
    picked = client.get(f"{base}?job={jobs[2].id}&other={str(jobs[0].id)[:8]}").text

    assert "lr (3 jobs)" in chooser and 'id="table"' not in chooser and f"{base}" in client.get(base[:-8]).text
    rows = _rows(page)
    assert rows["loss"] == ["0.123457", "2", "-"] and rows["eval.acc"] == ["1", "-", "-"]
    assert rows["tags"][0] == "[&#34;a&#34;]" and rows["State"] == ["Queued"] * 3 and rows["GPU"] == ["RTX 3060"] * 3
    assert "<b>x" not in page and "lr-10: It has no outputs/metrics.json." in page
    assert _rows(picked)["loss"] == ["2", "0.123457"]
    assert 'href="/help/compute-jobs#comparing-jobs"' in page
    assert 'id="comparing-jobs"' in client.get("/help/compute-jobs").text


@pytest.mark.parametrize("value", [None, 0.1234567, 3, True, "text", ["a", 1], {"a": {"b": 1}, "c": 2}])
def test_the_table_says_what_the_cli_says(value) -> None:
    given = value if isinstance(value, dict) else {"x": value}
    assert job_compare._flat(given) == CLI._flat(given)
    for each in job_compare._flat(given).values():
        assert job_compare.cell(each) == CLI._cell(each)


@pytest.mark.parametrize(
    ("content", "says"),
    [
        (b"[1]", "isn&#39;t a JSON object"),
        (b"\xff\xfe", "isn&#39;t valid JSON"),
        (b'{"a":' * 50_000, "isn&#39;t valid JSON"),
        (b" " * (job_compare.MAX_BYTES + 1), "is over 256 KB"),
    ],
)
def test_metrics_that_cant_be_read_are_said(client, project, queue, store, content, says) -> None:  # noqa: F811
    job = queue("train")
    _put(store, job, "outputs/metrics.json", content)
    page = client.get(f"/projects/{project.id}/compute/compare?job={job.id}")
    assert page.status_code == 200 and says in page.text.replace("isn't", "isn&#39;t")


def test_the_runtime_counts_from_when_the_runner_started() -> None:
    at = datetime(2026, 12, 1, tzinfo=UTC)

    def said(started: int | None, *runners: int | None, exit_code: int | None = 0, state="failed", whole=None) -> str:
        rows = [SimpleNamespace(runner_started_at=None if m is None else at + timedelta(minutes=m)) for m in runners]
        begun = None if started is None else at + timedelta(minutes=started)
        ended = {"ended_at": at + timedelta(minutes=70), "exit_code": exit_code}
        job = SimpleNamespace(started_at=begun, instances=rows, cluster=whole, state=ComputeJobState(state), **ended)
        return job_compare.runtime(job, now=at)

    assert [said(None, 3), said(9, 8, 30), said(5)] == ["1h07m", "1h02m", "1h05m"]
    assert [said(None, None), said(None)] == ["-", "-"]
    assert said(None, 3, exit_code=None) == "-"  # its machine was lost, and then it waited
    assert said(None, 3, exit_code=None, state="succeeded") == "1h07m"  # a smoke test
    # Several machines: from when all of them were ready.
    assert said(1, 2, whole=SimpleNamespace(started_at=at + timedelta(minutes=40))) == "30m"
    assert said(1, 2, whole=SimpleNamespace(started_at=None)) == "-"


def test_text_that_no_page_can_hold(client, project, queue, store) -> None:  # noqa: F811
    job = queue("train")
    _put(store, job, "outputs/metrics.json", r'{"note": "cut \ud83d", "\ud83d": 1, "list": ["\ud83d"]}')
    page = client.get(f"/projects/{project.id}/compute/compare?job={job.id}")
    assert page.status_code == 200 and _rows(page.text)["note"] == ["cut ?"] and _rows(page.text)["?"] == ["1"]


def test_comparing_at_most_a_hundred_and_only_what_exists(client, project, queue, store, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(job_compare, "MAX_JOBS", 1)
    jobs = [queue("a"), queue("b")]
    base = f"/projects/{project.id}/compute/compare"

    many = client.get(f"{base}?job={jobs[0].id}&job={jobs[1].id}")

    assert many.status_code == 422 and "at most 1 jobs" in many.text and len(_rows(many.text)["Cost"]) == 1
    assert client.get(f"{base}?sweep=nope").status_code == 422
    for other in ("zzzzzzzz", "ab", "0" * 12, "%"):
        assert "You have no job" in client.get(base, params={"other": other}).text


def test_another_projects_job_only_for_its_team(client, login_as, project, queue, store, approved_project) -> None:  # noqa: F811
    job = queue("secret-run")
    theirs = approved_project(login_as(OTHER_MEMBER_SUB), login_as(REVIEWER_SUB))
    login_as(OTHER_MEMBER_SUB)

    page = client.get(f"/projects/{theirs.id}/compute/compare?other={job.id}")

    assert page.status_code == 422 and "You have no job" in page.text and "secret-run" not in page.text


def test_only_the_team_and_admins(client, login_as, project, queue, db_session, store) -> None:  # noqa: F811
    job, box = queue("train"), _box(db_session, project, login_as(MEMBER_SUB))
    base = f"/projects/{project.id}"
    paths = [
        f"{base}/compute/compare",
        f"{base}/compute/{job.id}/logs",
        f"{base}/compute/{job.id}/downloads",
        f"{base}/files/workspaces/{box.workspace_id}/downloads",
    ]
    for sub, status in ((MEMBER_SUB, 200), (ADMIN_SUB, 200), (REVIEWER_SUB, 403), (OTHER_MEMBER_SUB, 404)):
        login_as(sub)
        assert [client.get(path).status_code for path in paths] == [status] * 4


def test_the_addresses_of_everything_a_job_left(client, project, queue, store) -> None:  # noqa: F811
    job = queue("Train: big/one")
    empty = client.get(f"/projects/{project.id}/compute/{job.id}").text
    # live.js brings the button once there are files, and it brings no scripts.
    assert "data-download-all" not in empty and "/static/js/download-all.js" in empty
    for name in ("outputs/a/model.pt", "checkpoints/1", "logs/attempt-1.log"):
        _put(store, job, name, "xy")

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text
    answer = client.get(f"/projects/{project.id}/compute/{job.id}/downloads")

    assert f'data-name="Train-big-one-{str(job.id)[:8]}"' in page and "Only the checkpoints" in page
    assert answer.headers["cache-control"] == "no-store"
    files = answer.json()["files"]
    assert [each["path"] for each in files] == ["outputs/a/model.pt", "checkpoints/1", "logs/attempt-1.log"]
    assert all(each["url"] and each["size"] == 2 and each["type"] == "file" for each in files)


def test_the_addresses_of_a_whole_workspace(client, login_as, project, db_session, store) -> None:  # noqa: F811
    box = _box(db_session, project, login_as(MEMBER_SUB))
    _saved(store, box)
    base = f"/projects/{project.id}/files/workspaces/{box.workspace_id}"

    assert f'data-download-all="{base}/downloads"' in client.get(base).text
    files = {each["path"]: each for each in client.get(f"{base}/downloads").json()["files"]}

    assert files["data"]["type"] == "dir" and files["train.py"]["mode"] == 0o755 and files["train.py"]["url"]
    assert files["py"]["type"] == "link" and files["py"]["target"] == "/usr/bin/python3" and not files["py"]["url"]
    assert files["data/x.csv"]["mtime"] == 1_763_000_000


def test_storage_that_doesnt_answer(client, login_as, project, queue, store, monkeypatch) -> None:  # noqa: F811
    job = queue("train")

    def fail(*args, **kwargs):
        raise StorageError("no")

    monkeypatch.setattr(store, "list_prefix", fail)
    monkeypatch.setattr(store, "read_prefix", fail)
    base = f"/projects/{project.id}/compute"
    answer = client.get(f"{base}/{job.id}/downloads")
    assert answer.status_code == 503 and "didn't answer" in answer.json()["error"]
    assert "Storage didn't answer" in client.get(f"{base}/{job.id}/logs").text
    assert "storage didn&#39;t answer" in client.get(f"{base}/compare?job={job.id}").text


def test_the_output_of_an_earlier_attempt(client, project, queue, db_session, store) -> None:  # noqa: F811
    job = queue("train")
    job.attempts = 3
    db_session.flush()
    for number in (1, 2):
        _put(store, job, f"logs/attempt-{number}.log", f"words of {number}\n")
    url = f"/projects/{project.id}/compute/{job.id}"

    newest, first = client.get(url).text, client.get(f"{url}?attempt=1").text

    assert "words of 2" in newest and "Attempt 3 has no output yet." in newest and '?attempt=1#output"' in newest
    assert "words of 1" in first and "words of 2" not in first and "Always the newest" in first
    assert "Attempt 9 left no output" in client.get(f"{url}?attempt=9").text


def test_each_machines_output_on_one_page(client, login_as, project, cluster, store) -> None:  # noqa: F811
    login_as(MEMBER_SUB)
    _put(store, cluster.members[1], "logs/attempt-1.log", "from the second\n")
    url = f"/projects/{project.id}/compute/{cluster.members[0].id}"

    page = client.get(f"{url}/logs").text

    assert f'href="{url}/logs"' in client.get(url).text
    assert page.count("No output yet.") == 2 and "from the second" in page.split('id="machine-2"')[1]


def test_only_the_active_jobs(client, project, queue, db_session) -> None:  # noqa: F811
    done, waiting = queue("done-job"), queue("waiting-job")
    done.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    base = f"/projects/{project.id}/compute"

    active = client.get(f"{base}?show=active").text

    assert "waiting-job" in active and "done-job" not in active and "Show all 2" in active
    waiting.state = ComputeJobState.CANCELLED
    db_session.flush()
    assert "No active jobs." in client.get(f"{base}?show=active").text
    assert "done-job" in client.get(base).text


def test_the_attempts_with_a_log(login_as, queue, store) -> None:
    job = queue("train")
    for number in (1, 10, 2):
        _put(store, job, f"logs/attempt-{number}.log", "x")
    _put(store, job, "outputs/attempt-7.log", "x")
    files = compute_files.list_files(store, actor_for(login_as(MEMBER_SUB)), job=job)
    assert compute_files.log_attempts(files) == [1, 2, 10]
