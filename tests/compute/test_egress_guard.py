"""The proof that an import worker is behind its egress proxy (`krater.compute.egress_guard`)."""

from __future__ import annotations

import socketserver
import threading
from contextlib import contextmanager

import pytest

from krater.compute import egress_guard
from krater.compute.egress_guard import Unguarded


@contextmanager
def _server(answer: bytes):
    asked: list[bytes] = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            asked.append(self.request.recv(1000))
            self.request.sendall(answer)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server.server_address[1], asked
        finally:
            server.shutdown()


REFUSES = b"HTTP/1.1 403 The host is not a public address\r\n\r\n"


def test_a_proxy_that_refuses_and_no_other_route_pass(monkeypatch) -> None:
    with _server(REFUSES) as (port, asked), _server(b"") as (closed, _):
        pass
    with _server(REFUSES) as (port, asked):
        monkeypatch.setattr(egress_guard, "OUTSIDE", [("127.0.0.1", closed)])
        egress_guard.prove(f"http://127.0.0.1:{port}")
    assert [line.split()[1] for line in asked] == [b"10.0.0.1:443", b"169.254.169.254:443"]


def test_a_direct_route_fails(monkeypatch) -> None:
    with _server(REFUSES) as (port, _), _server(b"") as (open_port, _):
        monkeypatch.setattr(egress_guard, "OUTSIDE", [("127.0.0.1", open_port)])
        with pytest.raises(Unguarded, match="without the egress proxy"):
            egress_guard.prove(f"http://127.0.0.1:{port}")


@pytest.mark.parametrize("answer", [b"HTTP/1.1 200 OK\r\n\r\n", b"HTTP/1.1 502 no\r\n\r\n", b""])
def test_a_proxy_that_does_not_refuse_fails(monkeypatch, answer: bytes) -> None:
    monkeypatch.setattr(egress_guard, "OUTSIDE", [])
    with _server(answer) as (port, _), pytest.raises(Unguarded, match="did not refuse"):
        egress_guard.prove(f"http://127.0.0.1:{port}")


@pytest.mark.parametrize("proxy", ["http://127.0.0.1:1", "egress-proxy", "http://nowhere.invalid:3128", "http://x:y"])
def test_no_proxy_fails(monkeypatch, proxy: str) -> None:
    monkeypatch.setattr(egress_guard, "OUTSIDE", [])
    with pytest.raises(Unguarded, match="can't reach its egress proxy"):
        egress_guard.prove(proxy)
