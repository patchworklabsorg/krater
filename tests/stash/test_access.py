"""`StashClient.check_access` and the fail-open `AccessChecker`, against a fake Stash (`httpx.MockTransport`)."""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx
import pytest

from krater.config import Settings
from krater.stash import access as access_module
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, READABLE, Access, AccessChecker
from krater.stash.client import StashClient
from krater.weave import StubWeaveClient, WeaveUnavailableError

STASH_URL = "https://stash.test"
REPO = "https://github.com/someone/rover"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _access_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alembic's `fileConfig` (run by the `engine` fixture) disables loggers that already exist."""
    monkeypatch.setattr(access_module.logger, "disabled", False)


class Recorder:
    def __init__(self, answer: Handler) -> None:
        self.answer = answer
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)


def _client(handler: Handler) -> StashClient:
    return StashClient(STASH_URL, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _json(status: int, body: dict) -> Handler:
    return lambda request: httpx.Response(status, json=body)


def _checker(handler: Handler, weave: StubWeaveClient | None = None, *, stash_url: str = STASH_URL) -> AccessChecker:
    settings = Settings(stash_url=stash_url)
    return AccessChecker(settings, weave or StubWeaveClient(), client=_client(handler))


def test_the_client_asks_with_the_url_and_the_bearer_token() -> None:
    stash = Recorder(_json(200, {"url": REPO, "result": "needs_access", "bot": "pwlbot", "hint": "Stash's hint"}))

    response = _client(stash).check_access(REPO, token="tok")

    [request] = stash.requests
    assert request.method == "GET"
    assert request.url.path == "/api/v1/access"
    assert request.url.params["url"] == REPO
    assert request.headers["Authorization"] == "Bearer tok"
    assert (response.status, response.result, response.bot, response.hint) == (
        200,
        "needs_access",
        "pwlbot",
        "Stash's hint",
    )


def test_the_client_reads_a_null_bot() -> None:
    response = _client(_json(200, {"url": REPO, "result": "readable", "bot": None, "hint": None})).check_access(
        REPO, token="tok"
    )

    assert (response.result, response.bot, response.hint) == ("readable", None, None)


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (422, {"error": "url_required"}, "url_required"),
        (503, {"error": "weave_unavailable"}, "weave_unavailable"),
        (200, {"result": "something_new"}, None),  # not the contract: no result
    ],
)
def test_the_client_has_no_result_for_other_answers(status: int, body: dict, error: str | None) -> None:
    response = _client(_json(status, body)).check_access(REPO, token="tok")

    assert (response.status, response.result, response.error) == (status, None, error)


def test_a_network_error_has_no_status() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    response = _client(fail).check_access(REPO, token="tok")

    assert response.status is None
    assert response.error is not None and "ConnectError" in response.error


@pytest.mark.parametrize("result", [READABLE, NEEDS_ACCESS, NOT_CHECKED])
def test_the_checker_passes_stashs_result_on(result: str) -> None:
    checker = _checker(_json(200, {"url": REPO, "result": result, "bot": "pwlbot", "hint": None}))

    assert checker.result(REPO) == Access(result, "pwlbot")


def test_the_checker_asks_once_per_url() -> None:
    stash = Recorder(_json(200, {"url": REPO, "result": "readable", "bot": "pwlbot", "hint": None}))
    checker = _checker(stash)

    checker.result(REPO)
    checker.result(REPO)

    assert len(stash.requests) == 1


def test_without_a_stash_url_the_checker_asks_nobody() -> None:
    stash = Recorder(_json(200, {"result": "needs_access"}))
    weave = StubWeaveClient()

    assert _checker(stash, weave, stash_url="").result(REPO) == Access(NOT_CHECKED)
    assert stash.requests == []
    assert weave.stash_token_requests == 0


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize(
    "handler",
    [
        timeout,
        _json(500, {"error": "unexpected"}),
        _json(503, {"error": "weave_unavailable"}),
        _json(429, {"error": "rate_limited"}),
        _json(403, {"error": "forbidden"}),
        lambda request: httpx.Response(502, text="<html>bad gateway</html>"),
    ],
)
def test_a_failure_takes_the_link_unchecked_and_stops_asking(handler: Handler, caplog) -> None:
    stash = Recorder(handler)
    checker = _checker(stash)

    with caplog.at_level(logging.WARNING, logger=access_module.__name__):
        assert checker.result(REPO) == Access(NOT_CHECKED)
        assert checker.result("https://github.com/someone/other") == Access(NOT_CHECKED)

    assert len(stash.requests) == 1  # gave up for the rest of the request
    assert "taken unchecked" in caplog.text
    assert "stub-stash-token" not in caplog.text


def test_a_401_drops_the_cached_token() -> None:
    weave = StubWeaveClient()

    assert _checker(_json(401, {"error": "unauthorized"}), weave).result(REPO) == Access(NOT_CHECKED)
    assert weave.stash_token_invalidations == 1


@pytest.mark.parametrize("error", [WeaveUnavailableError("down"), ValueError("Weave's answer wasn't JSON")])
def test_no_token_from_weave_takes_the_link_unchecked(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    weave = StubWeaveClient()

    def no_token() -> str:
        raise error

    monkeypatch.setattr(weave, "stash_token", no_token)
    stash = Recorder(_json(200, {"result": "needs_access"}))

    assert _checker(stash, weave).result(REPO) == Access(NOT_CHECKED)
    assert stash.requests == []


def test_any_other_error_in_the_call_takes_the_link_unchecked(caplog) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("Authorization: Bearer stub-stash-token")

    with caplog.at_level(logging.WARNING, logger=access_module.__name__):
        assert _checker(broken).result(REPO) == Access(NOT_CHECKED)

    assert "RuntimeError" in caplog.text
    assert "stub-stash-token" not in caplog.text


def test_an_invalid_url_takes_the_link_unchecked() -> None:
    # `httpx.InvalidURL` is not an `httpx.HTTPError`, so the client lets it through; the checker catches it.
    def invalid(request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("bad host")

    assert _checker(invalid).result(REPO) == Access(NOT_CHECKED)


def test_the_checker_gives_connecting_its_own_short_timeout() -> None:
    checker = AccessChecker(Settings(stash_url=STASH_URL, stash_access_timeout_seconds=15), StubWeaveClient())

    timeout = checker._stash_client()._http.timeout
    assert (timeout.connect, timeout.read) == (access_module.CONNECT_TIMEOUT_SECONDS, 15)
    checker.close()
