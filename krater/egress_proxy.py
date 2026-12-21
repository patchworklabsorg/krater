"""The one way out for the import worker (docs/compute/images.md, "Running the imports").

The import worker runs on a Docker network with no route out (docker-compose.yml, `imports`), because `apptainer`
fetches from a registry a member chose: it resolves the name itself and follows redirects to any host. This proxy is the
only other container there. It takes only `CONNECT host:443`, resolves the host once, refuses
it unless every address is public (`krater.registry.is_public`), and connects to an address it checked, so a DNS
answer that changes later changes nothing. A tool that ignores the proxy reaches nothing.

    python -m krater.egress_proxy [--port 3128] [--forward PORT:HOST:PORT ...]

`--forward` passes one port on to one fixed place: the import worker reaches the database and the storage this way, and
nothing else on their network.

It reads no Krater settings and holds no secrets. It logs refusals without the host, which can name a member's image.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable

from krater.registry import is_public

logger = logging.getLogger(__name__)

PORT = 3128
#: Registries, their token servers and their CDNs all answer here.
ALLOWED_PORT = 443
HEAD_BYTES = 16 << 10
#: For the request, the lookup and the connection. A tunnel itself ends when a side closes it or it goes quiet.
SETUP_SECONDS = 15.0
QUIET_SECONDS = 300.0
MAX_TUNNELS = 64

Resolver = Callable[[str], Awaitable[list[str]]]
Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


class Refused(Exception):
    """Why the proxy won't connect. The client sees it as the answer's reason, so it ends up in the import's error."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status


async def system_resolve(host: str) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(host, ALLOWED_PORT, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in found))


def _target(line: str) -> str:
    """The host in `CONNECT host:443 HTTP/1.1`."""
    parts = line.split()
    if len(parts) != 3 or parts[0] != "CONNECT":
        raise Refused(405, "Only HTTPS goes through this proxy")
    host, _, port = parts[1].rpartition(":")
    if port != str(ALLOWED_PORT) or not host:
        raise Refused(403, f"Only port {ALLOWED_PORT} goes through this proxy")
    return host.removeprefix("[").removesuffix("]")


async def _addresses(host: str, resolve: Resolver) -> list[str]:
    """The host's addresses, all public."""
    try:
        found = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            found = await resolve(host)
        except (OSError, UnicodeError):
            raise Refused(502, "The host does not resolve") from None
    if not found or not all(is_public(address) for address in found):
        raise Refused(403, "The host is not a public address")
    return found


class EgressProxy:
    """`resolve` and `connect` are for tests."""

    def __init__(self, *, resolve: Resolver = system_resolve, connect: Connector = asyncio.open_connection) -> None:
        self._resolve = resolve
        self._connect = connect
        self._tunnels = asyncio.Semaphore(MAX_TUNNELS)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with self._tunnels:
            try:
                upstream = await asyncio.wait_for(self._open(reader), SETUP_SECONDS)
            except (Refused, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError) as exc:
                refused = exc if isinstance(exc, Refused) else Refused(502, "The host could not be reached")
                logger.warning("krater.egress_proxy: refused a connection (%s)", refused)
                with contextlib.suppress(OSError):
                    writer.write(f"HTTP/1.1 {refused.status} {refused}\r\nContent-Length: 0\r\n\r\n".encode())
                    await writer.drain()
                writer.close()
                return
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await tunnel((reader, writer), upstream)

    async def _open(self, reader: asyncio.StreamReader) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        head = await reader.readuntil(b"\r\n\r\n")
        addresses = await _addresses(_target(head.split(b"\r\n", 1)[0].decode("latin-1")), self._resolve)
        error: OSError | None = None
        for address in addresses:
            try:
                return await self._connect(address, ALLOWED_PORT)
            except OSError as exc:
                error = exc
        raise error or OSError("no address")


async def tunnel(
    client: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    *,
    quiet: float | None = QUIET_SECONDS,
) -> None:
    """Copy both ways until both sides have finished, one breaks, or neither has sent anything for `quiet` seconds."""
    loop = asyncio.get_running_loop()
    last = loop.time()

    async def copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal last
        while data := await reader.read(64 << 10):
            last = loop.time()
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    async def watch() -> None:
        while quiet is None or loop.time() - last < quiet:
            await asyncio.sleep(min(quiet or 60, 10))

    copies = asyncio.gather(copy(client[0], upstream[1]), copy(upstream[0], client[1]))
    watcher = asyncio.ensure_future(watch())
    try:
        await asyncio.wait({copies, watcher}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (copies, watcher):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, OSError):
                await task
        client[1].close()
        upstream[1].close()


def forwarder(host: str, port: int) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            upstream = await asyncio.wait_for(asyncio.open_connection(host, port), SETUP_SECONDS)
        except (TimeoutError, OSError) as exc:
            logger.warning("krater.egress_proxy: can't reach the forwarded port %d (%s)", port, type(exc).__name__)
            writer.close()
            return
        # A database connection can be quiet for hours.
        await tunnel((reader, writer), upstream, quiet=None)

    return serve


def _forward(text: str) -> tuple[int, str, int]:
    listen, host, port = text.split(":")
    return int(listen), host, int(port)


async def run(port: int, forwards: list[tuple[int, str, int]]) -> None:
    servers = [await asyncio.start_server(EgressProxy().serve, "0.0.0.0", port, limit=HEAD_BYTES)]
    for listen, host, target in forwards:
        servers.append(await asyncio.start_server(forwarder(host, target), "0.0.0.0", listen))
    logger.info("krater.egress_proxy: listening on %d", port)
    await asyncio.gather(*(server.serve_forever() for server in servers))


def main() -> None:
    parser = argparse.ArgumentParser(description="The import worker's way out: public hosts, port 443.")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--forward", type=_forward, action="append", default=[], metavar="PORT:HOST:PORT")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run(args.port, args.forward))


if __name__ == "__main__":
    main()
