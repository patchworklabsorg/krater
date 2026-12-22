"""`krater.net_retry`: a DNS lookup that got no answer is asked again, and nothing else is."""

from __future__ import annotations

import socket

import httpx
import pytest

from krater import net_retry
from krater.lambda_cloud.client import LambdaClient
from krater.lambda_cloud.errors import LambdaUnavailableError
from krater.lambda_cloud.types import LaunchRequest
from krater.net_retry import GIVE_UP_SECONDS, WAITS, LookupRetry, lookup_failed
from krater.vast import CreateInstance, VastClient, VastUnavailableError

NO_ANSWER = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
NO_SUCH_NAME = socket.gaierror(socket.EAI_NONAME, "Name or service not known")


def _no_answer() -> httpx.ConnectError:
    error = httpx.ConnectError(str(NO_ANSWER))
    error.__cause__ = NO_ANSWER
    return error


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


def test_vast_is_asked_again_after_a_lookup_with_no_answer(caplog, monkeypatch) -> None:
    # Alembic's `fileConfig` (run by the `engine` fixture) disables loggers that already exist.
    monkeypatch.setattr(net_retry.logger, "disabled", False)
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
    # A request that may have reached the provider must not be sent again: it could rent a second machine. (Vast's
    # client also repeats the calls that are safe to repeat: tests/vast/test_client.py.)
    sleeps: list[float] = []
    transport = Flaky(error, body={})
    with pytest.raises(LambdaUnavailableError):
        _lambda(transport, sleeps).instance_types()
    assert (transport.calls, sleeps) == (1, [])


def test_a_lookup_that_keeps_failing_is_not_tried_again_on_top() -> None:
    sleeps: list[float] = []
    transport = Flaky(*[NO_ANSWER] * 9, body={"instances": []})
    with pytest.raises(VastUnavailableError):
        _vast(transport, sleeps).list_instances()
    assert transport.calls == 3 and sleeps == list(WAITS)


def test_after_giving_up_it_asks_once_until_the_pause_ends() -> None:
    now = [0.0]
    sleeps: list[float] = []
    calls: list[int] = []
    retry = LookupRetry("Vast", sleep=sleeps.append, clock=lambda: now[0])

    def down() -> None:
        calls.append(1)
        raise _no_answer()

    def tries() -> int:
        calls.clear()
        with pytest.raises(httpx.ConnectError):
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
    with pytest.raises(httpx.ConnectError):
        retry(lambda: (_ for _ in ()).throw(_no_answer()))
    sleeps.clear()

    assert retry(lambda: "ok") == "ok"

    answers = iter([_no_answer(), "ok"])

    def flaky() -> str:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert retry(flaky) == "ok"
    assert sleeps == [WAITS[0]]


def _rent_on_vast(transport: httpx.BaseTransport, sleeps: list[float]) -> str:
    request = CreateInstance(image="ghcr.io/alice/train:v3", disk_gb=32, label="krater-test")
    return _vast(transport, sleeps).create_instance("1001", request)


def _rent_on_lambda(transport: httpx.BaseTransport, sleeps: list[float]) -> str:
    request = LaunchRequest(label="krater-test-00001-", user_data="#cloud-config\n")
    return _lambda(transport, sleeps).create_instance("gpu_1x_a10@us-east-1", request)


@pytest.mark.parametrize(
    ("rent", "answer", "unavailable"),
    [
        (_rent_on_vast, {"new_contract": 7}, VastUnavailableError),
        (_rent_on_lambda, {"data": {"instance_ids": ["7"]}}, LambdaUnavailableError),
    ],
)
def test_a_create_is_repeated_only_when_it_was_never_sent(rent, answer: dict, unavailable) -> None:
    never_sent = Flaky(NO_ANSWER, body=answer)
    assert rent(never_sent, []) == "7"
    assert never_sent.calls == 2

    sent = Flaky(httpx.ReadTimeout("slow"), body=answer)
    try:
        raise _no_answer()
    except httpx.ConnectError:  # the create's error now has the DNS error in its chain
        with pytest.raises(unavailable):
            rent(sent, [])
    assert sent.calls == 1


def test_lambdas_launch_gap_counts_from_the_launch_that_was_sent() -> None:
    now = [0.0]
    sent: list[float] = []

    def sleep(seconds: float) -> None:
        now[0] += seconds

    class Slow(Flaky):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if self.errors:
                now[0] += 8  # the resolver's own wait
            else:
                sent.append(now[0])
            return super().handle_request(request)

    transport = Slow(NO_ANSWER, NO_ANSWER, body={"data": {"instance_ids": ["7"]}})
    http = httpx.Client(transport=transport)
    client = LambdaClient("key", ssh_key_name="k", http_client=http, sleep=sleep, clock=lambda: now[0])
    for label in ("krater-test-00001-", "krater-test-00002-"):
        client.create_instance("gpu_1x_a10@us-east-1", LaunchRequest(label=label, user_data="#cloud-config\n"))

    assert sent == [22.0, 34.0]


def test_a_real_clients_failed_lookup_is_recognised(monkeypatch) -> None:
    # httpcore hides the socket's error with `raise ... from None`: only a real client shows the real chain.
    def getaddrinfo(*args, **kwargs):
        raise NO_ANSWER

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with httpx.Client(trust_env=False) as http, pytest.raises(httpx.ConnectError) as raised:
        http.get("https://console.vast.example/")

    assert lookup_failed(raised.value)
