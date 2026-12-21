"""Proof that this worker can build a member's image without reaching anything inside (docs/compute/images.md,
"Running the imports"). A setting can only claim that; `prove` asks the network, before each build."""

from __future__ import annotations

import socket
from urllib.parse import urlsplit

SECONDS = 3
#: Where a worker with a way out could get to: the internet, a cloud's metadata, a private network.
OUTSIDE = [("1.1.1.1", 443), ("8.8.8.8", 53), ("169.254.169.254", 80), ("10.0.0.1", 443)]
#: What the proxy must refuse.
INSIDE = ["10.0.0.1", "169.254.169.254"]


class Unguarded(Exception):
    """This worker isn't safely behind the egress proxy. The message is safe for an alert."""


def no_direct_route(address: tuple[str, int]) -> None:
    try:
        socket.create_connection(address, timeout=SECONDS).close()
    except OSError:
        return
    raise Unguarded(f"The import worker can reach {address[0]}:{address[1]} without the egress proxy.")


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
    for address in OUTSIDE:
        no_direct_route(address)
