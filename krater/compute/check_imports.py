"""Check an import worker where it runs, before turning imports on (docs/compute/images.md, "Running the imports"):

    docker compose exec import-worker python -m krater.compute.check_imports

It has no way out but the egress proxy, the proxy refuses inside addresses, the database and the storage answer through
their two ports, the bucket is private, and `apptainer` builds a small image from each of three registries. It leaves
nothing behind. Exits 1 if anything is wrong.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import tempfile
import uuid
from collections.abc import Callable

import sqlalchemy as sa

from krater.compute.egress_guard import (
    OUTSIDE,
    Unknown,
    no_default_route,
    no_direct_route,
    no_host_on_its_network,
    proxy_refuses,
)
from krater.compute.image_import import IMAGES_PREFIX, PRIVACY_CHECK_KEY, builder_for, tool_versions
from krater.config import get_settings
from krater.db import get_sessionmaker
from krater.storage import get_job_image_store

#: The Docker host too, where the worker runs in Docker.
ROUTES = [*OUTSIDE, ("host.docker.internal", 22)]
INSIDE = ["169.254.169.254", "127.0.0.1", "10.0.0.1", "100.100.100.100", "[::1]", "[::ffff:169.254.169.254]"]
IMAGES = ["alpine:3.20", "ghcr.io/linuxcontainers/alpine:3.20", "quay.io/prometheus/busybox:latest"]


def database_answers() -> None:
    with get_sessionmaker()() as session:
        session.execute(sa.text("SELECT 1 FROM image_imports LIMIT 1"))


def bucket_is_private() -> None:
    if get_settings().s3_mode != "live":
        raise AssertionError("KRATER_S3_MODE isn't live, so there is no storage to check")
    if not get_job_image_store().refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise AssertionError("it answers without a login")


def stores_a_file() -> None:
    store, key = get_job_image_store(), f"{IMAGES_PREFIX}check-imports-{uuid.uuid4()}"
    with tempfile.NamedTemporaryFile() as file:
        file.write(b"check")
        file.flush()
        store.upload_file(key, file.name)
    try:
        if store.read_prefix(key, 10) != b"check":
            raise AssertionError("it read back something else")
    finally:
        store.delete(key)


def builds(image: str) -> None:
    settings = get_settings()
    # A folder of its own, which the import task doesn't take for one that a build left behind.
    with tempfile.TemporaryDirectory(prefix="krater-check-", dir=settings.compute_image_work_dir or None) as work:
        builder = dataclasses.replace(builder_for(settings), work_dir=work)
        builder.build_sif(image, os.path.join(work, "image.sif"))


def main() -> int:
    print(f"tools   {', '.join(tool_versions())}", flush=True)
    proxy = get_settings().compute_image_egress_proxy
    checks: list[tuple[str, Callable[[], None]]] = [
        *((f"no direct route to {host}:{port}", lambda a=(host, port): no_direct_route(a)) for host, port in ROUTES),
        ("no default route", no_default_route),
        ("no Docker host on its network", lambda: no_host_on_its_network(proxy)),
        *((f"the proxy refuses {host}", lambda h=host: proxy_refuses(proxy, h)) for host in INSIDE),
        ("the database answers", database_answers),
        ("the bucket for images is private", bucket_is_private),
        ("the bucket for images stores a file", stores_a_file),
        *((f"builds {image}", lambda i=image: builds(i)) for image in IMAGES),
    ]
    failed = 0
    for name, check in checks:
        try:
            check()
        except Unknown as exc:
            print(f"skipped {name}: {exc}", flush=True)
        except Exception as exc:
            failed += 1
            print(f"FAILED  {name}: {exc}", flush=True)
        else:
            print(f"ok      {name}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
