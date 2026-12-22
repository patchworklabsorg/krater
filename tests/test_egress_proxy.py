"""The import worker's egress proxy (`krater.egress_proxy`): what it refuses, and which address it connects to."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from krater import egress_proxy
from krater.egress_proxy import EgressProxy

PUBLIC = "93.184.216.34"


def _ask(request: str, *, answers: list[list[str]] | None = None, send: bytes = b"") -> tuple[bytes, list, list]:
    """What a client gets for `request`, the names the proxy looked up and the addresses it connected to. The far side
    is an echo server; each lookup takes the next of `answers`."""
    looked_up: list[str] = []
    connected: list[tuple[str, int]] = []
    queue = list(answers or [])

    async def resolve(host: str) -> list[str]:
        looked_up.append(host)
        if not queue:
            raise OSError("no such name")
        return queue.pop(0)

    async def run() -> bytes:
        async def echo(reader, writer) -> None:
            writer.write(await reader.read())
            writer.close()

        far = await asyncio.start_server(echo, "127.0.0.1", 0)

        async def connect(address: str, port: int):
            connected.append((address, port))
            return await asyncio.open_connection("127.0.0.1", far.sockets[0].getsockname()[1])

        near = await asyncio.start_server(EgressProxy(resolve=resolve, connect=connect).serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", near.sockets[0].getsockname()[1])
        writer.write(request.encode() + b"\r\n\r\n" + send)
        writer.write_eof()
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        near.close()
        far.close()
        return answer

    return asyncio.run(run()), looked_up, connected


def test_a_public_host_gets_a_tunnel_to_the_address_that_was_checked() -> None:
    # The second answer is what a registry's DNS would say to a second lookup: there is none.
    answer, looked_up, connected = _ask(
        "CONNECT ghcr.io:443 HTTP/1.1", answers=[[PUBLIC], ["169.254.169.254"]], send=b"hello"
    )
    assert answer.startswith(b"HTTP/1.1 200") and answer.endswith(b"hello")
    assert looked_up == ["ghcr.io"]
    assert connected == [(PUBLIC, 443)]


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.5",
        "172.17.0.1",
        "192.168.1.1",
        "127.0.0.1",
        "0.0.0.0",
        "169.254.169.254",
        "100.100.100.100",  # carrier-grade NAT: a tailnet
        "224.0.1.1",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:10.0.0.5",
        "64:ff9b::a00:5",  # NAT64 of 10.0.0.5
        "2002:a00:5::1",  # 6to4 of 10.0.0.5
    ],
)
def test_a_name_that_answers_with_an_inside_address_is_refused(address: str) -> None:
    answer, _, connected = _ask("CONNECT registry.example.com:443 HTTP/1.1", answers=[[PUBLIC, address]])
    assert answer.startswith(b"HTTP/1.1 403 The host is not a public address")
    assert connected == []


@pytest.mark.parametrize("host", ["169.254.169.254", "[::1]", "10.0.0.5", "[::ffff:127.0.0.1]"])
def test_an_inside_address_is_refused(host: str) -> None:
    answer, looked_up, connected = _ask(f"CONNECT {host}:443 HTTP/1.1")
    assert answer.startswith(b"HTTP/1.1 403") and not looked_up and not connected


@pytest.mark.parametrize(
    ("request_line", "status"),
    [
        ("CONNECT ghcr.io:5432 HTTP/1.1", b"403"),
        ("CONNECT ghcr.io HTTP/1.1", b"403"),
        ("GET http://ghcr.io/v2/ HTTP/1.1", b"405"),
        ("nonsense", b"405"),
        ("CONNECT unknown.example:443 HTTP/1.1", b"502"),
    ],
)
def test_anything_else_is_refused(request_line: str, status: bytes) -> None:
    answer, _, connected = _ask(request_line)
    assert answer.split()[1] == status and not connected


def test_a_refusal_is_logged_without_the_host() -> None:
    with patch("krater.egress_proxy.logger") as log:
        _ask("CONNECT secret-project.example.com:443 HTTP/1.1", answers=[["10.0.0.5"]])
    said = str(log.mock_calls)
    assert "not a public address" in said and "secret-project" not in said


def test_a_quiet_tunnel_ends() -> None:
    async def run() -> bytes:
        async def silent(reader, writer) -> None:
            await reader.read()
            writer.close()

        far = await asyncio.start_server(silent, "127.0.0.1", 0)

        async def serve(reader, writer) -> None:
            upstream = await asyncio.open_connection("127.0.0.1", far.sockets[0].getsockname()[1])
            await egress_proxy.tunnel((reader, writer), upstream, quiet=0.05)

        near = await asyncio.start_server(serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", near.sockets[0].getsockname()[1])
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        near.close()
        far.close()
        return answer

    assert asyncio.run(run()) == b""


def test_a_forwarded_port_goes_to_its_one_place() -> None:
    async def run() -> bytes:
        async def echo(reader, writer) -> None:
            writer.write(await reader.read())
            writer.close()

        far = await asyncio.start_server(echo, "127.0.0.1", 0)
        listen, host, port = egress_proxy._forward(f"5432:127.0.0.1:{far.sockets[0].getsockname()[1]}")
        assert listen == 5432
        near = await asyncio.start_server(egress_proxy.forwarder(host, port), "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", near.sockets[0].getsockname()[1])
        writer.write(b"SELECT 1")
        writer.write_eof()
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        near.close()
        far.close()
        return answer

    assert asyncio.run(run()) == b"SELECT 1"
