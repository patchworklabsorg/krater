"""Check an import worker where it runs, before turning imports on (docs/compute/images.md, "Running the imports"):

    docker compose exec import-worker python -m krater.compute.check_imports

It has no way out but the egress proxy, the proxy refuses inside addresses, and `apptainer` builds a small image from
each of three registries. Stores nothing. Exits 1 if anything is wrong.
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
from collections.abc import Callable
from urllib.parse import urlsplit

from krater.compute.image_import import builder_for
from krater.config import get_settings

SECONDS = 5
#: Where a worker with a way out could get to: the internet, a cloud's metadata, a private network, the Docker host.
OUTSIDE = [("1.1.1.1", 443), ("169.254.169.254", 80), ("10.0.0.1", 443), ("host.docker.internal", 22)]
INSIDE = ["169.254.169.254", "127.0.0.1", "10.0.0.1", "100.100.100.100", "[::1]", "[::ffff:169.254.169.254]"]
IMAGES = ["alpine:3.20", "ghcr.io/linuxcontainers/alpine:3.20", "quay.io/prometheus/busybox:latest"]


def no_direct_route(address: tuple[str, int]) -> None:
    try:
        socket.create_connection(address, timeout=SECONDS).close()
    except OSError:
        return
    raise AssertionError("it connected")


def proxy_refuses(host: str) -> None:
    proxy = urlsplit(os.environ["HTTPS_PROXY"])
    with socket.create_connection((proxy.hostname, proxy.port), timeout=SECONDS) as connection:
        connection.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
        answer = connection.recv(200).split(b"\r\n")[0].decode()
    if " 403 " not in answer:
        raise AssertionError(f"it answered {answer!r}")


def builds(image: str) -> None:
    settings = get_settings()
    with tempfile.TemporaryDirectory(dir=settings.compute_image_work_dir or None) as work:
        builder_for(settings).build_sif(image, os.path.join(work, "image.sif"))


def main() -> int:
    checks: list[tuple[str, Callable[[], None]]] = [
        *((f"no direct route to {host}:{port}", lambda a=(host, port): no_direct_route(a)) for host, port in OUTSIDE),
        *((f"the proxy refuses {host}", lambda h=host: proxy_refuses(h)) for host in INSIDE),
        *((f"builds {image}", lambda i=image: builds(i)) for image in IMAGES),
    ]
    failed = 0
    for name, check in checks:
        try:
            check()
        except Exception as exc:
            failed += 1
            print(f"FAILED  {name}: {exc}", flush=True)
        else:
            print(f"ok      {name}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
