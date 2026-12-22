"""`krater.http_client.api_client`: a connection that fails to open is tried again; a sent request never is."""

from __future__ import annotations

import socket
import threading

import httpx
import pytest

from krater import http_client


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_client, "getproxies", dict)


@pytest.fixture
def server():
    """A server that answers 200 (or hangs up without an answer when `hang_up` is set), counting connections."""
    listener = socket.create_server(("127.0.0.1", 0))
    state = {"connections": 0, "hang_up": False, "url": f"http://127.0.0.1:{listener.getsockname()[1]}/"}

    def serve() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            state["connections"] += 1
            with connection:
                connection.recv(65536)
                if not state["hang_up"]:
                    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    yield state
    listener.close()


def _dns_fails(monkeypatch: pytest.MonkeyPatch, times: int) -> list[int]:
    real, calls = socket.create_connection, []

    def create_connection(*args, **kwargs):
        calls.append(1)
        if len(calls) <= times:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        return real(*args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    return calls


def test_a_name_lookup_that_fails_once_is_tried_again(server, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _dns_fails(monkeypatch, times=1)
    with http_client.api_client(timeout_seconds=5) as client:
        assert client.get(server["url"]).status_code == 200
    assert len(calls) == 2


def test_a_host_that_stays_away_is_given_up_on(server, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _dns_fails(monkeypatch, times=99)
    with http_client.api_client(timeout_seconds=5, connect_retries=1) as client, pytest.raises(httpx.ConnectError):
        client.get(server["url"])
    assert len(calls) == 2


def test_a_request_that_was_sent_is_never_sent_twice(server) -> None:
    server["hang_up"] = True
    with http_client.api_client(timeout_seconds=5) as client, pytest.raises(httpx.HTTPError):
        client.post(server["url"], json={"rent": 1})
    assert server["connections"] == 1


def test_a_configured_proxy_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_client, "getproxies", lambda: {"https": "http://proxy.test:3128"})
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    client = http_client.api_client(timeout_seconds=5)
    assert client._mounts  # httpx's own proxy routes, which a transport of ours would switch off
