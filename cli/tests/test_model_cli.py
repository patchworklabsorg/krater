"""`krater submit --model`: a model that Krater downloads before the command starts."""

from __future__ import annotations

import json

import httpx
import pytest
from test_cli import JOB, PROJECT, SUBMIT, Fake, _login

from krater_cli.api import KraterError
from krater_cli.main import run
from krater_cli.resolve import ResolveError


class ModelFake(Fake):
    knows_models = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        response = super().handler(request)
        if request.method == "POST" and request.url.path.endswith("/jobs") and response.status_code == 201:
            job = response.json()
            if self.knows_models:
                job["model"] = job["body"].get("model")
            return httpx.Response(201, json={**job, "machines": job["body"].get("machines", 1)})
        return response


@pytest.fixture
def fake() -> ModelFake:
    return ModelFake()


@pytest.fixture
def http(fake: ModelFake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def test_a_model_and_its_split_are_sent(http, fake) -> None:
    _login(http, [])
    args = [*SUBMIT, "--limit", "0.1", "--model", "Qwen/Qwen3-8B"]
    assert run(args, http=http, say=lambda _: None) == 0
    assert fake.jobs[-1]["body"]["model"] == "Qwen/Qwen3-8B" and "split_model" not in fake.jobs[-1]["body"]
    assert run([*args, "--machines", "4", "--split-model"], http=http, say=lambda _: None) == 0
    assert fake.jobs[-1]["body"]["split_model"] is True


def test_a_split_without_a_model_is_refused(http, fake) -> None:
    _login(http, [])
    args = [*SUBMIT, "--limit", "0.1", "--machines", "2", "--split-model"]
    with pytest.raises(KraterError, match="--split-model needs --model"):
        run(args, http=http, say=lambda _: None)


def test_a_job_file_names_it_too(http, fake, tmp_path) -> None:
    _login(http, [])
    file = tmp_path / "job.toml"
    file.write_text('model = "Qwen/Qwen3-8B"\nmachines = 2\nsplit_model = true\n')
    assert run([*SUBMIT, "--limit", "0.1", "--file", str(file)], http=http, say=lambda _: None) == 0
    body = fake.jobs[-1]["body"]
    assert (body["model"], body["machines"], body["split_model"]) == ("Qwen/Qwen3-8B", 2, True)


def test_an_older_krater_that_would_run_it_without_the_model_is_stopped(http, fake) -> None:
    _login(http, [])
    fake.knows_models = False
    with pytest.raises(KraterError, match="doesn't take --model yet"):
        run([*SUBMIT, "--limit", "0.1", "--model", "Qwen/Qwen3-8B"], http=http, say=lambda _: None)
    assert any(r.url.path == f"/api/v1/jobs/{JOB}/cancel" for r in fake.requests)


class WishFake(Fake):
    """A Krater with a list of models that a team asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.models: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if path == f"/projects/{PROJECT}/models" and request.method == "GET":
            return httpx.Response(200, json={"models": self.models})
        if path == f"/projects/{PROJECT}/models":
            row = {"id": "w1", "name": json.loads(request.content)["model"], "state": "waiting", "note": "Soon."}
            self.models.append({**row, "fetched_bytes": 1024**3, "total_bytes": 4 * 1024**3})
            return httpx.Response(201, json=self.models[-1])
        if path.startswith(f"/projects/{PROJECT}/models/"):
            self.models = [each for each in self.models if each["id"] != path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"cancelled": "x"})
        return super().handler(request)


def test_models_are_fetched_listed_and_cancelled() -> None:
    fake, said = WishFake(), []
    http = httpx.Client(transport=httpx.MockTransport(fake.handler))
    _login(http, [])
    run(["models", "fetch", PROJECT, "Qwen/Qwen3-8B"], http=http, say=said.append)
    assert said[-1].startswith("Krater fetches Qwen/Qwen3-8B (4.0 GB).")
    run(["models", "list", PROJECT], http=http, say=said.append)
    text = "\n".join(said)
    assert "waiting" in text and "1.0 GB of 4.0 GB" in text and "Qwen/Qwen3-8B: Soon." in text
    with pytest.raises(ResolveError, match="has no model"):
        run(["models", "cancel", PROJECT, "acme/other"], http=http, say=said.append)
    run(["models", "cancel", PROJECT, "Qwen/Qwen3-8B"], http=http, say=said.append)
    assert fake.models == [] and said[-1] == "Qwen/Qwen3-8B is off the list."
