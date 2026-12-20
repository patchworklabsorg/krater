"""`krater submit --provider`, and a job file's `provider`."""

from __future__ import annotations

import httpx
import pytest
from test_cli import JOB, SUBMIT, Fake, _login

from krater_cli.api import KraterError
from krater_cli.main import run


class ProviderFake(Fake):
    """A Krater that answers with the job's provider, as one with providers per job does."""

    knows_provider = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        response = super().handler(request)
        if request.method == "POST" and request.url.path.endswith("/jobs") and response.status_code == 201:
            job = response.json()
            if self.knows_provider:
                job["provider"] = job["body"].get("provider", "vast")
                self.jobs[-1] = job
            return httpx.Response(201, json=job)
        return response


@pytest.fixture
def fake() -> ProviderFake:
    return ProviderFake()


@pytest.fixture
def http(fake: ProviderFake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def test_provider_is_sent(http, fake) -> None:
    _login(http, [])
    assert run([*SUBMIT, "--limit", "0.1", "--provider", "Azure"], http=http, say=lambda _: None) == 0
    assert fake.jobs[-1]["body"]["provider"] == "azure"


def test_without_provider_none_is_sent(http, fake) -> None:
    _login(http, [])
    assert run([*SUBMIT, "--limit", "0.1"], http=http, say=lambda _: None) == 0
    assert "provider" not in fake.jobs[-1]["body"]


def test_a_job_file_names_the_provider(http, fake, tmp_path) -> None:
    _login(http, [])
    path = tmp_path / "job.toml"
    path.write_text('provider = "azure"\n', encoding="utf-8")
    assert run([*SUBMIT, "--limit", "0.1", "--file", str(path)], http=http, say=lambda _: None) == 0
    assert fake.jobs[-1]["body"]["provider"] == "azure"


def test_an_older_krater_that_ignores_it_gets_the_job_cancelled(http, fake) -> None:
    _login(http, [])
    fake.knows_provider = False
    with pytest.raises(KraterError, match="doesn't take --provider yet"):
        run([*SUBMIT, "--limit", "0.1", "--provider", "azure"], http=http, say=lambda _: None)
    assert any(r.url.path == f"/api/v1/jobs/{JOB}/cancel" for r in fake.requests)
