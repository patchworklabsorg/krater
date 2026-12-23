"""Check an import worker where it runs, before turning imports on (docs/compute/images.md, "Running the imports"):

    docker compose exec import-worker python -m krater.compute.check_imports

It has no way out but the egress proxy, the proxy refuses inside addresses, the database and the storage answer through
their two ports, the bucket is private, `apptainer` builds a small image from each of three registries, and with image
scans on `trivy` gets its database and finds a private key. With image signing on it signs a SIF. It leaves nothing
behind. Exits 1 if anything is wrong.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import sqlalchemy as sa

from krater.compute import image_signing
from krater.compute.egress_guard import (
    OUTSIDE,
    Unknown,
    no_default_route,
    no_direct_route,
    no_host_on_its_network,
    proxy_refuses,
)
from krater.compute.image_import import IMAGES_PREFIX, PRIVACY_CHECK_KEY, builder_for, tool_versions
from krater.compute.image_scanner import PRIVATE_KEY, TrivyScanner, blob_path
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


def scans() -> None:
    settings = get_settings()
    with tempfile.TemporaryDirectory(prefix="krater-check-", dir=settings.compute_image_work_dir or None) as work:
        builder = dataclasses.replace(builder_for(settings), work_dir=work)
        scanner = TrivyScanner(builder)
        scanner.prepare(datetime.now(UTC))
        fake = f"-----BEGIN PRIVATE KEY-----\n{base64.b64encode(os.urandom(48)).decode()}\n-----END PRIVATE KEY-----\n"
        image = os.path.join(work, "layers")
        os.makedirs(os.path.dirname(blob_path(image, "")))
        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode="w:gz") as tar:
            info = tarfile.TarInfo("app/key")
            info.size = len(fake)
            tar.addfile(info, io.BytesIO(fake.encode()))
        blobs = []
        for body in (b"{}", layer.getvalue()):
            blobs.append({"digest": f"sha256:{hashlib.sha256(body).hexdigest()}", "size": len(body)})
            with open(blob_path(image, blobs[-1]["digest"]), "wb") as file:
                file.write(body)
        layers = [blobs[1] | {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"}]
        found = scanner.scan_layers(image, {"config": blobs[0], "layers": layers}).secrets
        if [(each["type"], each["path"]) for each in found] != [(PRIVATE_KEY, "/app/key")]:
            raise AssertionError("it didn't find the private key")
        builder.build_sif(IMAGES[0], os.path.join(work, "image.sif"))
        scanner.scan_sif(os.path.join(work, "image.sif"))


def signs() -> None:
    settings = get_settings()
    with tempfile.TemporaryDirectory(prefix="krater-check-", dir=settings.compute_image_work_dir or None) as work:
        builder = dataclasses.replace(builder_for(settings), work_dir=work)
        path = os.path.join(work, "image.sif")
        builder.build_sif(IMAGES[0], path)
        image_signing.signer_for(settings, builder).sign(path)  # which also verifies it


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
    if get_settings().compute_image_scans:
        checks.append(("the scanner gets its database, finds a private key and reads a SIF", scans))
    if get_settings().compute_image_signing_keys:
        checks.append(("it has the image signing key, and signs and verifies a SIF", signs))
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
