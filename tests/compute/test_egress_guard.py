"""The proof that an import worker is behind its egress proxy (`krater.compute.egress_guard`)."""

from __future__ import annotations

import socket
import socketserver
import threading
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import pytest

from krater.compute import egress_guard
from krater.compute.egress_guard import Unguarded, Unknown


@contextmanager
def _server(answer: bytes):
    asked: list[bytes] = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            asked.append(self.request.recv(1000))
            self.request.sendall(answer)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        try:
            yield server.server_address[1], asked
        finally:
            server.shutdown()


@pytest.fixture(autouse=True)
def closed_network(monkeypatch):
    """These tests run on machines with a way out."""
    monkeypatch.setattr(egress_guard, "ROUTES_4", "/nowhere")
    monkeypatch.setattr(egress_guard, "ROUTES_6", "/nowhere")


REFUSES = b"HTTP/1.1 403 The host is not a public address\r\n\r\n"


def test_a_proxy_that_refuses_and_no_other_route_pass(monkeypatch) -> None:
    with _server(REFUSES) as (port, asked):
        monkeypatch.setattr(egress_guard, "OUTSIDE", [])
        egress_guard.prove(f"http://127.0.0.1:{port}")
    assert [line.split()[1] for line in asked] == [b"10.0.0.1:443", b"169.254.169.254:443"]


@pytest.mark.parametrize(
    ("error", "raises"),
    [
        (ConnectionRefusedError(), Unguarded),  # something answered
        (socket.gaierror(), Unknown),
        (TimeoutError(), None),
        (OSError(101, "Network is unreachable"), None),
    ],
)
def test_what_a_failed_connection_says_about_a_route(error: OSError, raises) -> None:
    with (
        patch("krater.compute.egress_guard.socket.create_connection", side_effect=error),
        pytest.raises(raises) if raises else nullcontext(),
    ):
        egress_guard.no_direct_route(("10.0.0.1", 443))


HEAD_4 = "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
#: 172.20.0.0/16, as `/proc/net/route` writes it on a little-endian machine.
NETWORK_4 = "eth0 000014AC 00000000 0001 0 0 0 0000FFFF 0 0 0\n"
ZERO_6 = "0" * 32
REFUSED_6 = f"{ZERO_6} 00 {ZERO_6} 00 {ZERO_6} ffffffff 00000001 00000000 00200200 lo\n"


@pytest.mark.parametrize(
    ("four", "six", "open_"),
    [
        (NETWORK_4, REFUSED_6, False),
        (NETWORK_4 + "eth0 00000000 010014AC 0003 0 0 0 00000000 0 0 0\n", REFUSED_6, True),
        (NETWORK_4, f"{ZERO_6} 00 {ZERO_6} 00 fd00{'0' * 27}1 00000400 00000001 00000000 00000003 eth0\n", True),
    ],
)
def test_a_default_route_fails(monkeypatch, tmp_path, four: str, six: str, open_: bool) -> None:
    (tmp_path / "4").write_text(HEAD_4 + four)
    (tmp_path / "6").write_text(six)
    monkeypatch.setattr(egress_guard, "ROUTES_4", str(tmp_path / "4"))
    monkeypatch.setattr(egress_guard, "ROUTES_6", str(tmp_path / "6"))
    with pytest.raises(Unguarded, match="default route") if open_ else nullcontext():
        egress_guard.no_default_route()


@pytest.mark.parametrize(("proxy_at", "tried"), [("172.20.0.3", [("172.20.0.1", 22)]), ("172.20.0.1", [])])
def test_the_docker_host_on_its_own_network_is_tried(monkeypatch, tmp_path, proxy_at: str, tried: list) -> None:
    (tmp_path / "4").write_text(HEAD_4 + NETWORK_4)
    monkeypatch.setattr(egress_guard, "ROUTES_4", str(tmp_path / "4"))
    monkeypatch.setattr(egress_guard.socket, "gethostname", lambda: "me")
    monkeypatch.setattr(egress_guard.socket, "gethostbyname", {"proxy": proxy_at, "me": "172.20.0.2"}.__getitem__)
    asked: list = []
    monkeypatch.setattr(egress_guard, "no_direct_route", asked.append)
    egress_guard.no_host_on_its_network("http://proxy:3128")
    assert asked == tried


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
