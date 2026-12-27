"""`krater move` of a running job."""

from __future__ import annotations

import json

import httpx
import pytest
from test_cli import JOB, Fake, _login

from krater_cli.api import KraterError
from krater_cli.main import run


class MoveFake(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, dict]] = []
        self.loses = self.gone = False

    def api(self, request: httpx.Request, path: str) -> httpx.Response:
        action = path.rsplit("/", 1)[1]
        if action not in ("move", "stay"):
            return super().api(request, path)
        if self.gone:
            raise httpx.ReadTimeout("no answer")
        body = json.loads(request.content or b"{}") or {}
        self.sent.append((action, body))
        if self.loses and action == "move" and not body.get("confirm_loss"):
            return httpx.Response(409, json={"error": "It never stored a checkpoint.", "confirm": "confirm_loss"})
        return httpx.Response(200, json={**self.details[JOB], "state": "running", "kind": "job"})


@pytest.fixture
def fake() -> MoveFake:
    found = MoveFake()
    found.details[JOB] = {**found.details[JOB], "state": "running", "kind": "job"}
    return found


@pytest.fixture
def http(fake: MoveFake) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handler))


def test_it_sends_what_was_asked(http, fake) -> None:
    _login(http, [])
    said: list[str] = []
    assert run(["move", JOB], http=http, say=said.append) == 0
    assert "saves its checkpoints first" in said[0] and "--stop" in said[1]
    argv = ["move", JOB, "--wait", "--machine", "x/y", "--reason", "Needed"]
    assert run(argv, http=http, say=said.append) == 0
    assert run(["move", JOB, "--stop"], http=http, say=said.append) == 0
    assert fake.sent == [("move", {}), ("move", {"reason": "Needed", "wait": True, "machine": "x/y"}), ("stay", {})]
    assert "stays where it is" in said[-1]


def test_it_asks_before_work_is_lost(http, fake) -> None:
    _login(http, [])
    fake.loses = True
    said: list[str] = []
    assert run(["move", JOB], http=http, say=said.append, prompt=lambda _: "n") == 1
    assert said[0] == "It never stored a checkpoint." and "Nothing was changed" in said[-1] and len(fake.sent) == 1
    assert run(["move", JOB], http=http, say=said.append, prompt=lambda _: "y") == 0
    assert fake.sent[-1] == ("move", {"confirm_loss": True})
    fake.sent.clear()
    assert run(["move", JOB, "--yes"], http=http, say=said.append) == 0 and len(fake.sent) == 1


def test_a_lost_answer_isnt_sent_again(http, fake) -> None:
    _login(http, [])
    fake.gone = True
    with pytest.raises(KraterError, match="may or may not have heard"):
        run(["move", JOB], http=http, say=lambda _: None)


def test_a_box_takes_none_of_the_options(http, fake) -> None:
    _login(http, [])
    fake.details[JOB]["kind"] = "box"
    said: list[str] = []
    assert run(["move", JOB, "--wait"], http=http, say=said.append) == 2 and not fake.sent
