"""What `krater submit` says of the machines that can run a job (`fit` in Krater's answers)."""

from __future__ import annotations

import httpx
import pytest
from test_cli import SUBMIT, Fake, _login

from krater_cli.main import run

FEW = {"can_start": False, "text": "10 machines can take this job now, but it needs 12."}


class FitFake(Fake):
    fit: dict | None = FEW

    def handler(self, request: httpx.Request) -> httpx.Response:
        response = super().handler(request)
        if request.method == "POST" and request.url.path.endswith(("/jobs", "/jobs/estimate")) and response.is_success:
            return httpx.Response(response.status_code, json={**response.json(), "fit": self.fit})
        return response


@pytest.fixture
def fake() -> FitFake:
    return FitFake()


def _never(_: str) -> str:
    raise AssertionError("a script must not be asked")


def _run(http, *more: str) -> str:
    said: list[str] = []
    _login(http, [])
    assert run([*SUBMIT, "--limit", "0.1", *more], http=http, say=said.append, prompt=_never) == 0
    return "\n".join(said)


def test_a_submit_warns_and_asks_nothing(http, fake) -> None:
    said = _run(http)
    assert "Warning: too few machines can run it. 10 machines can take" in said and "krater cancel" in said
    assert len(fake.jobs) == 1


def test_a_sweep_warns_once(http, fake) -> None:
    assert _run(http, "--command", "python t.py --lr $lr", "--sweep", "lr=1,2,3").count("Warning") == 1


def test_no_warning_when_it_can_start_or_krater_doesnt_say(http, fake) -> None:
    for fit in ({**FEW, "can_start": True}, None):
        fake.fit = fit
        assert "Warning" not in _run(http)


def test_an_estimate_says_it_and_how_many_jobs_there_are(http, fake) -> None:
    assert FEW["text"] in _run(http, "--estimate")
    assert "jobs" not in fake.estimated[-1]
    assert FEW["text"] in _run(http, "--command", "python t.py --lr $lr", "--sweep", "lr=1,2,3", "--estimate")
    assert fake.estimated[-1]["jobs"] == 3
