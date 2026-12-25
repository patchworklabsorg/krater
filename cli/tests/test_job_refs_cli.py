"""`krater submit --checkpoints-from`, and another job's files as `--input`."""

from __future__ import annotations

import httpx
import pytest
from test_cli import JOB, SUBMIT, Fake, _login

from krater_cli.api import KraterError
from krater_cli.main import _landing, run

FIRST = "0f8fad5b-d9cb-469f-a165-70867728950e"


class RefFake(Fake):
    knows = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        response = super().handler(request)
        if request.method == "POST" and request.url.path.endswith("/jobs") and response.status_code == 201:
            job = response.json()
            if self.knows:
                job["checkpoints_from"] = job["body"].get("checkpoints_from")
            return httpx.Response(201, json=job)
        return response


@pytest.fixture
def fake() -> RefFake:
    return RefFake()


@pytest.fixture
def http(fake: RefFake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def test_both_are_sent(http, fake) -> None:
    _login(http, [])
    args = [*SUBMIT, "--limit", "0.1", "--checkpoints-from", FIRST, "--input", f"job:{FIRST}/outputs/"]
    assert run(args, http=http, say=lambda _: None) == 0
    body = fake.jobs[-1]["body"]
    assert body["checkpoints_from"] == FIRST and body["inputs"] == [f"job:{FIRST}/outputs/"]


def test_a_job_file_names_it_too(http, fake, tmp_path) -> None:
    _login(http, [])
    file = tmp_path / "job.toml"
    file.write_text(f'checkpoints_from = "{FIRST}"\n')
    assert run([*SUBMIT, "--limit", "0.1", "--file", str(file)], http=http, say=lambda _: None) == 0
    assert fake.jobs[-1]["body"]["checkpoints_from"] == FIRST


def test_an_older_krater_that_would_start_from_nothing_is_stopped(http, fake) -> None:
    _login(http, [])
    fake.knows = False
    with pytest.raises(KraterError, match="doesn't take --checkpoints-from yet"):
        run([*SUBMIT, "--limit", "0.1", "--checkpoints-from", FIRST], http=http, say=lambda _: None)
    assert any(r.url.path == f"/api/v1/jobs/{JOB}/cancel" for r in fake.requests)


def test_where_an_input_is_in_the_folder() -> None:
    assert _landing("data/") == "data" and _landing(f"job:{FIRST}/outputs/a.pt") == f"jobs/{FIRST}/outputs/a.pt"
