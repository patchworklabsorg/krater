"""`krater definitions`, and `krater submit --definition`."""

from __future__ import annotations

import json

import httpx
import pytest
from test_cli import PROJECT, SUBMIT, SUBMIT_4090, Fake, _login

from krater_cli.main import run
from krater_cli.resolve import ResolveError

ROW = {
    "id": "d1",
    "version": 2,
    "state": "approved",
    "built": True,
    "building": False,
    "submitted_at": "2026-12-21T12:00:00+00:00",
}


class DefinitionsFake(Fake):
    submitted: dict | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/projects/{PROJECT}/definitions":
            if request.method == "GET":
                return httpx.Response(200, json={"definitions": [ROW]})
            self.submitted = json.loads(request.content)
            return httpx.Response(201, json={**ROW, "state": "pending", "url": "https://krater.test/d"})
        return super().handler(request)


@pytest.fixture
def fake() -> DefinitionsFake:
    return DefinitionsFake()


@pytest.fixture
def http(fake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def _without_image(argv: list[str]) -> list[str]:
    at = argv.index("--image")
    return argv[:at] + argv[at + 2 :]


def test_a_file_is_sent_as_it_is(http, fake, tmp_path) -> None:
    _login(http, [])
    path = tmp_path / "image.def"
    path.write_bytes(b"Bootstrap: docker\r\nFrom: ubuntu:24.04\r\n")
    lines: list[str] = []
    assert run(["definitions", "submit", PROJECT, str(path), "--note", "first"], http=http, say=lines.append) == 0
    assert fake.submitted == {"content": "Bootstrap: docker\r\nFrom: ubuntu:24.04\r\n", "note": "first"}
    assert "Submitted version 2 for review: https://krater.test/d" in "\n".join(lines)


def test_a_file_that_isnt_text_is_refused_here(http, fake, tmp_path) -> None:
    _login(http, [])
    path = tmp_path / "image.sif"
    path.write_bytes(b"\xff\xfe\x00")
    for name in (path, tmp_path / "missing.def"):
        with pytest.raises(ResolveError, match="Couldn't read"):
            run(["definitions", "submit", PROJECT, str(name)], http=http, say=lambda _: None)
    assert fake.submitted is None


def test_the_list_shows_what_can_run(http) -> None:
    _login(http, [])
    lines: list[str] = []
    assert run(["definitions", "list", PROJECT], http=http, say=lines.append) == 0
    text = "\n".join(lines)
    assert "approved" in text and "yes" in text and "2026-12-21 12:00" in text


def test_a_job_names_a_version_and_no_image(http, fake) -> None:
    _login(http, [])
    args = [*_without_image(SUBMIT), "--limit", "0.1", "--definition", "2"]
    assert run(args, http=http, say=lambda _: None) == 0
    body = fake.jobs[-1]["body"]
    assert body["definition"] == 2 and "image" not in body


def test_many_jobs_use_one_version(http, fake) -> None:
    _login(http, [])
    args = [*_without_image(SUBMIT_4090), "--definition", "2", "--count", "15"]
    assert run(args, http=http, say=lambda _: None) == 0
    assert [job["body"]["definition"] for job in fake.jobs] == [2] * 15


def test_a_definition_doesnt_go_with_an_image(http, fake) -> None:
    _login(http, [])
    assert run([*SUBMIT, "--limit", "0.1", "--definition", "2"], http=http, say=lambda _: None) != 0
    assert fake.jobs == []


def test_krater_run_refuses_one(http) -> None:
    lines: list[str] = []
    assert run(["run", "--definition", "2", "--command", "true"], http=http, say=lines.append) == 2
    assert "apptainer build" in "\n".join(lines)
