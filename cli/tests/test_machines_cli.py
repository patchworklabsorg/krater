"""`krater submit --machines`: one job on several machines, and one machine's log and files."""

from __future__ import annotations

import json

import httpx
import pytest
from test_cli import JOB, PROJECT, SUBMIT, SUBMIT_CODE, Fake, _code_folder, _login

from krater_cli import code as code_mod
from krater_cli.api import Krater, KraterError
from krater_cli.main import _job_price, run

MEMBERS = [
    {"number": n, "id": f"{n:08d}-0000-4000-8000-000000000000", "state": state, "state_reason": None, "exit_code": code}
    for n, state, code in ((1, "succeeded", 0), (2, "failed", 3))
]


class ClusterFake(Fake):
    """A Krater that answers with the job's machines, as one with cluster jobs does."""

    knows_machines = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        response = super().handler(request)
        if request.method == "POST" and request.url.path.endswith("/jobs") and response.status_code == 201:
            job = response.json()
            if self.knows_machines:
                job["machines"] = job["body"].get("machines", 1)
            return httpx.Response(201, json=job)
        return response


@pytest.fixture
def fake() -> ClusterFake:
    return ClusterFake()


@pytest.fixture
def http(fake: ClusterFake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def test_machines_and_a_command_for_one_are_sent(http, fake) -> None:
    _login(http, [])
    lines: list[str] = []
    args = [*SUBMIT, "--limit", "0.1", "--machines", "12", "--command-for", "1", "bash main.sh"]
    assert run(args, http=http, say=lines.append) == 0
    body = fake.jobs[-1]["body"]
    assert body["machines"] == 12 and body["machine_commands"] == {"1": "bash main.sh"}
    assert any("on 12 machines" in line for line in lines)


def test_a_machines_own_command_runs_in_the_code_folder_too(http, fake, tmp_path) -> None:
    _login(http, [])
    folder = _code_folder(tmp_path, {"train.py": "print('hi')", "main.py": ""})
    several = ["--machines", "2", "--command-for", "1", "python main.py"]

    assert run([*SUBMIT_CODE, "--code", folder, "--limit", "0.4", *several], http=http, say=lambda _: None) == 0

    body = fake.jobs[0]["body"]
    assert body["machine_commands"] == {"1": code_mod.collect(folder).command("python main.py")}


def test_one_machine_sends_nothing_new(http, fake) -> None:
    _login(http, [])
    assert run([*SUBMIT, "--limit", "0.1", "--machines", "1"], http=http, say=lambda _: None) == 0
    assert not {"machines", "machine_commands"} & fake.jobs[-1]["body"].keys()


def test_a_job_file_says_the_same_and_the_command_line_wins(http, fake, tmp_path) -> None:
    _login(http, [])
    path = tmp_path / "job.toml"
    path.write_text('machines = 4\n[command-for]\n1 = "bash main.sh"\n', encoding="utf-8")
    assert run([*SUBMIT, "--limit", "0.1", "-f", str(path), "--machines", "6"], http=http, say=lambda _: None) == 0
    body = fake.jobs[-1]["body"]
    assert body["machines"] == 6 and body["machine_commands"] == {"1": "bash main.sh"}


def test_a_sweeps_values_reach_every_machines_command(http, fake) -> None:
    _login(http, [])
    args = [
        *SUBMIT,
        "--command",
        "python w.py",
        "--limit",
        "0.1",
        "--machines",
        "2",
        "--command-for",
        "1",
        "bash main.sh",
        "--sweep",
        "lr=1,2",
    ]
    assert run(args, http=http, say=lambda _: None) == 0
    for job, lr in zip(fake.jobs[-2:], "12", strict=True):
        assert job["body"]["machine_commands"]["1"].endswith("; bash main.sh")
        assert f"lr={lr}" in job["body"]["machine_commands"]["1"] and f"lr={lr}" in job["body"]["command"]


def test_an_older_krater_that_would_run_it_on_one_machine_is_stopped(http, fake) -> None:
    _login(http, [])
    fake.knows_machines = False
    with pytest.raises(KraterError, match="doesn't take --machines yet"):
        run([*SUBMIT, "--limit", "0.1", "--machines", "4"], http=http, say=lambda _: None)
    assert any(r.url.path == f"/api/v1/jobs/{JOB}/cancel" for r in fake.requests)


def test_logs_of_one_machine(http, fake) -> None:
    _login(http, [])
    fake.details[JOB]["cluster"] = {"number": 1, "restarts": 0, "members": MEMBERS}
    try:
        run(["logs", JOB, "--machine", "2"], http=http, say=lambda _: None)
    except KraterError:
        pass  # the stand-in has no log for it: only which one was asked for counts
    assert any(r.url.path.endswith(f"/jobs/{MEMBERS[1]['id']}/logs") for r in fake.requests)
    with pytest.raises(KraterError, match="there is no machine 3"):
        run(["logs", JOB, "--machine", "3"], http=http, say=lambda _: None)


def test_logs_of_all_machines(http, fake, monkeypatch) -> None:
    _login(http, [])
    fake.details[JOB]["cluster"] = {"number": 1, "restarts": 0, "members": MEMBERS}
    texts = {MEMBERS[0]["id"]: "step 1\nstep 2\n", MEMBERS[1]["id"]: ""}
    asked: list[str] = []
    answer = Krater.get

    def _get(self, path: str):
        if "/logs" not in path:
            return answer(self, path)
        asked.append(path)
        log = {"text": texts[path.split("/")[2]], "attempt": 1, "size_bytes": 14, "truncated": False}
        return {**log, "preparing": "It gets its image."}

    monkeypatch.setattr(Krater, "get", _get)
    lines: list[str] = []
    assert run(["logs", JOB, "--machine", "all"], http=http, say=lines.append) == 0
    assert lines == ["[1] step 1", "[1] step 2", "[2] No output yet. It gets its image."]
    assert all(path.endswith("?bytes=4096") for path in asked)
    lines.clear()
    assert run(["--json", "logs", JOB, "--machine", "all"], http=http, say=lines.append) == 0
    assert [log["machine"] for log in json.loads(lines[0])["machines"]] == [1, 2]
    assert run(["logs", JOB, "--machine", "all", "-f"], http=http, say=lines.append) == 2


def test_the_list_of_jobs_can_be_shorter(http, fake, monkeypatch) -> None:
    _login(http, [])
    states = ["queued", "succeeded", "running", "failed"]
    row = {"kind": "job", "spend_cents": 0, "target_usd_per_hour": "0.1", "max_usd_per_hour": "0.1"}
    listed = [{**row, "id": f"{n}" * 36, "name": f"job-{n}", "state": state} for n, state in enumerate(states)]
    answer = Krater.get
    monkeypatch.setattr(
        Krater, "get", lambda self, path: {"jobs": listed} if path.endswith("/jobs") else answer(self, path)
    )

    def _names(*args: str) -> list[str]:
        lines: list[str] = []
        assert run(["jobs", PROJECT, *args], http=http, say=lines.append) == 0
        return [line.split()[-1] for line in lines if "job-" in line]

    assert _names() == ["job-0", "job-1", "job-2", "job-3"]
    assert _names("--active") == ["job-0", "job-2"]
    assert _names("-n", "3") == ["job-0", "job-1", "job-2"]
    assert _names("--active", "-n", "1") == ["job-0"]


def test_a_job_on_one_machine_has_only_machine_1(http, fake) -> None:
    _login(http, [])
    with pytest.raises(KraterError, match="The job has one machine"):
        run(["download", JOB, "--machine", "2"], http=http, say=lambda _: None)


def test_the_price_of_a_job_on_several_machines_is_for_all_of_them() -> None:
    job = {"target_usd_per_hour": "0.1500", "max_usd_per_hour": "0.1500", "machines": 3}
    assert _job_price(job) == "$0.4500"
    assert _job_price(job, long=True) == "$0.1500/h for each of its 3 machines ($0.4500/h together)"
    assert _job_price({**job, "machines": 1}, long=True) == "$0.1500/h"


def test_it_says_that_a_cluster_gets_all_gpus(http, fake) -> None:
    _login(http, [])
    for machines, says in (("2", True), ("1", False)):
        lines: list[str] = []
        args = [*SUBMIT, "--limit", "0.1", "--machines", machines, "--gpus", "1"]
        assert run(args, http=http, say=lines.append) == 0
        assert any("all GPUs of each machine" in line for line in lines) is says
