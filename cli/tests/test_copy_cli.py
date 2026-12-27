"""`krater copy`: an admin's changed copy of a team's job."""

from __future__ import annotations

import json

import httpx
import pytest
from test_cli import JOB, JOB_C, Fake, _login

from krater_cli.api import KraterError
from krater_cli.main import run


class CopyFake(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict] = []
        self.asks: list[str] = []
        self.gone = False

    def api(self, request: httpx.Request, path: str) -> httpx.Response:
        if path != f"/jobs/{JOB}/copy":
            return super().api(request, path)
        if self.gone:
            raise httpx.ReadTimeout("no answer")
        body = json.loads(request.content)
        self.sent.append(body)
        for ask in self.asks:
            if not body.get(ask):
                return httpx.Response(409, json={"error": f"Say yes to {ask}.", "confirm": ask})
        return httpx.Response(201, json={**self.details[JOB], "id": JOB_C, "summary": "Queued a copy of train."})


@pytest.fixture
def fake() -> CopyFake:
    return CopyFake()


@pytest.fixture
def http(fake: CopyFake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def test_it_sends_only_what_changes(http, fake) -> None:
    _login(http, [])
    said: list[str] = []
    argv = ["copy", JOB, "--reason", "10 fit", "--machines", "10", "--max-runtime", "2h", "--disk", "90"]
    assert run([*argv, "--command-for", "1", "lead", "--command-for", "12", ""], http=http, say=said.append) == 0
    assert fake.sent == [
        {
            "reason": "10 fit",
            "machines": 10,
            "disk_gb": 90,
            "max_runtime_minutes": 120,
            "machine_commands": {"1": "lead"},
        }
    ]
    assert said[0] == "Queued a copy of train. The team is told."


def test_it_asks_before_each_thing_that_needs_a_yes(http, fake) -> None:
    _login(http, [])
    fake.asks = ["confirm_restart", "confirm_transfer_cost"]
    said: list[str] = []
    argv = ["copy", JOB, "--reason", "Again"]
    assert run(argv, http=http, say=said.append, prompt=lambda _: "n") == 1
    assert len(fake.sent) == 1 and "Nothing was changed" in said[-1]
    assert run(argv, http=http, say=said.append, prompt=lambda _: "y") == 0
    assert fake.sent[-1]["confirm_restart"] and fake.sent[-1]["confirm_transfer_cost"]
    fake.sent.clear()
    assert run([*argv, "--yes"], http=http, say=said.append) == 0 and len(fake.sent) == 1


def test_a_lost_answer_isnt_sent_again(http, fake) -> None:
    _login(http, [])
    fake.gone = True
    with pytest.raises(KraterError, match="may or may not be queued"):
        run(["copy", JOB, "--reason", "Again"], http=http, say=lambda _: None)
