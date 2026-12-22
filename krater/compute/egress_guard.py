"""Proof that this worker can build a member's image without reaching anything inside (docs/compute/images.md,
"Running the imports"). A setting can only claim that; `prove` asks the network, before each build."""

from __future__ import annotations

import ipaddress
import socket
import struct
from urllib.parse import urlsplit

SECONDS = 3
#: Where a worker with a way out could get to: the internet, a cloud's metadata, a private network.
OUTSIDE = [("1.1.1.1", 443), ("8.8.8.8", 53), ("169.254.169.254", 80), ("10.0.0.1", 443)]
#: Linux's tables of this network's routes.
ROUTES_4 = "/proc/net/route"
ROUTES_6 = "/proc/net/ipv6_route"
#: What the proxy must refuse.
INSIDE = ["10.0.0.1", "169.254.169.254"]


class Unguarded(Exception):
    """This worker isn't safely behind the egress proxy. The message is safe for an alert."""


class Unknown(Exception):
    """A name doesn't resolve, so there was nothing to try."""


def no_direct_route(address: tuple[str, int]) -> None:
    try:
        socket.create_connection(address, timeout=SECONDS).close()
    except (ConnectionRefusedError, ConnectionResetError):
        pass  # it was reached
    except socket.gaierror:
        raise Unknown(f"{address[0]} doesn't resolve") from None
    except OSError:
        return
    raise Unguarded(f"The import worker can reach {address[0]}:{address[1]} without the egress proxy.")


def _routes(path: str) -> list[list[str]]:
    try:
        with open(path) as file:
            return [line.split() for line in file]
    except FileNotFoundError:
        return []  # no Linux, or no IPv6


def _address(field: str) -> int:
    """An address as `/proc/net/route` writes it: hex, in the machine's byte order."""
    return int.from_bytes(struct.pack("=I", int(field, 16)), "big")


def no_default_route() -> None:
    four = [row for row in _routes(ROUTES_4)[1:] if _address(row[1]) == 0 and _address(row[7]) == 0]
    # Linux lists a default route on `lo` that only refuses.
    six = [row for row in _routes(ROUTES_6) if int(row[0], 16) == 0 and row[1] == "00" and row[-1] != "lo"]
    if four or six:
        raise Unguarded("The import worker's network has a default route, so a way out.")


def no_host_on_its_network(proxy: str) -> None:
    """Docker gives the host the first address of a network, unless the network is `isolated`. Then the proxy or this
    worker can have it."""
    try:
        known = {socket.gethostbyname(name) for name in (urlsplit(proxy).hostname or "", socket.gethostname())}
    except OSError as exc:
        raise Unguarded(f"The import worker can't look up its own network ({type(exc).__name__}).") from exc
    for row in _routes(ROUTES_4)[1:]:
        network, mask = _address(row[1]), _address(row[7])
        first = str(ipaddress.IPv4Address(network + 1)) if network and mask != 0xFFFFFFFF else None
        if first and first not in known:
            no_direct_route((first, 22))


def proxy_refuses(proxy: str, host: str) -> None:
    try:
        parts = urlsplit(proxy)
        with socket.create_connection((parts.hostname, parts.port), timeout=SECONDS) as connection:
            connection.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
            answer = connection.recv(200).split(b"\r\n")[0].split()
    except (OSError, ValueError, TypeError) as exc:
        raise Unguarded(f"The import worker can't reach its egress proxy ({type(exc).__name__}).") from exc
    if len(answer) < 2 or answer[1] != b"403":
        raise Unguarded(f"The egress proxy did not refuse {host}.")


def prove(proxy: str) -> None:
    for host in INSIDE:
        proxy_refuses(proxy, host)
    no_default_route()
    no_host_on_its_network(proxy)
    for address in OUTSIDE:
        no_direct_route(address)
