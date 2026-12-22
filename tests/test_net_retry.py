"""`krater.net_retry`: a DNS lookup that got no answer is asked again, and nothing else is."""

from __future__ import annotations

import socket

import httpx
import pytest

from krater.lambda_cloud.client import LambdaClient
from krater.lambda_cloud.errors import LambdaUnavailableError
from krater.net_retry import GIVE_UP_SECONDS, WAITS, LookupRetry
from krater.vast import VastClient, VastUnavailableError

NO_ANSWER = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
NO_SUCH_NAME = socket.gaierror(socket.EAI_NONAME, "Name or service not known")


class Flaky(httpx.BaseTransport):
    """Fails with each of `errors` in turn, chained as httpx chains them, then answers with `body`."""

    def __init__(self, *errors: Exception, body: dict) -> None:
        self.errors = list(errors)
        self.body = body
        self.calls = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            if isinstance(error, httpx.HTTPError):
                raise error
            raise httpx.ConnectError(str(error)) from error
        return httpx.Response(200, json=self.body)


def _vast(transport: Flaky, sleeps: list[float]) -> VastClient:
    return VastClient("key", http_client=httpx.Client(transport=transport), sleep=sleeps.append)


def _lambda(transport: Flaky, sleeps: list[float]) -> LambdaClient:
    http = httpx.Client(transport=transport)
    return LambdaClient("key", ssh_key_name="k", http_client=http, sleep=sleeps.append)


def test_vast_is_asked_again_after_a_lookup_with_no_answer(caplog) -> None:
    sleeps: list[float] = []
    transport = Flaky(NO_ANSWER, NO_ANSWER, body={"instances": [], "next_token": None})

    assert _vast(transport, sleeps).list_instances(label_prefix="krater-") == []

    assert transport.calls == 3
    assert sleeps == list(WAITS)
    assert "the DNS lookup for Vast got no answer" in caplog.text


def test_lambda_is_asked_again_after_a_lookup_with_no_answer() -> None:
    sleeps: list[float] = []
    transport = Flaky(NO_ANSWER, body={"data": {}})

    assert _lambda(transport, sleeps).instance_types() == []

    assert transport.calls == 2
    assert sleeps == [WAITS[0]]


@pytest.mark.parametrize(
    "error",
    [NO_SUCH_NAME, ConnectionRefusedError("refused"), httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")],
)
def test_any_other_failure_is_sent_only_once(error: Exception) -> None:
    # A request that may have reached the provider must not be sent again: it could rent a second machine.
    for make, unavailable, ask in (
        (_vast, VastUnavailableError, lambda c: c.list_instances(label_prefix="krater-")),
        (_lambda, LambdaUnavailableError, lambda c: c.instance_types()),
    ):
        sleeps: list[float] = []
        transport = Flaky(error, body={})
        with pytest.raises(unavailable):
            ask(make(transport, sleeps))
        assert (transport.calls, sleeps) == (1, [])


def test_after_giving_up_it_asks_once_until_the_pause_ends() -> None:
    now = [0.0]
    sleeps: list[float] = []
    calls: list[int] = []
    retry = LookupRetry("Vast", sleep=sleeps.append, clock=lambda: now[0])

    def down() -> None:
        calls.append(1)
        raise NO_ANSWER

    def tries() -> int:
        calls.clear()
        with pytest.raises(socket.gaierror):
            retry(down)
        return len(calls)

    assert tries() == 3
    now[0] = GIVE_UP_SECONDS - 1
    assert tries() == 1
    now[0] = 2 * GIVE_UP_SECONDS
    assert tries() == 3


def test_a_lookup_that_works_again_ends_the_pause() -> None:
    sleeps: list[float] = []
    retry = LookupRetry("Vast", sleep=sleeps.append, clock=lambda: 0.0)
    with pytest.raises(socket.gaierror):
        retry(lambda: (_ for _ in ()).throw(NO_ANSWER))
    sleeps.clear()

    assert retry(lambda: "ok") == "ok"

    answers = iter([NO_ANSWER, "ok"])

    def flaky() -> str:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert retry(flaky) == "ok"
    assert sleeps == [WAITS[0]]
