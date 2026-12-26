"""`krater.registry`: parsing image references, asking a registry for a digest and an image's config (anonymously,
with a token), and refusing to reach hosts Krater must not."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from krater import registry as registry_module
from krater.config import get_settings
from krater.egress_proxy import EgressProxy
from krater.registry import (
    Blob,
    ImageUnavailable,
    LiveRegistry,
    RegistryError,
    RegistryPaused,
    UnsafeHostError,
    WrongPlatform,
    get_registry,
    parse_reference,
    scheduler_registry,
)

PUBLIC = "151.101.1.1"


def _public(host: str) -> list[str]:
    return [PUBLIC]


# --------------------------------------------------------------------------------------------------
# References
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("image", "registry", "repository", "tag", "pinned"),
    [
        ("ubuntu", "docker.io", "library/ubuntu", "latest", "ubuntu@"),
        ("ubuntu:24.04", "docker.io", "library/ubuntu", "24.04", "ubuntu@"),
        ("pytorch/pytorch:2.4.0-cuda12.1", "docker.io", "pytorch/pytorch", "2.4.0-cuda12.1", "pytorch/pytorch@"),
        ("ghcr.io/me/train:v3", "ghcr.io", "me/train", "v3", "ghcr.io/me/train@"),
        ("nvcr.io/nvidia/pytorch:24.01-py3", "nvcr.io", "nvidia/pytorch", "24.01-py3", "nvcr.io/nvidia/pytorch@"),
        ("registry.example.com:5000/team/app", "registry.example.com:5000", "team/app", "latest", None),
        ("index.docker.io/library/alpine:3", "docker.io", "library/alpine", "3", "alpine@"),
    ],
)
def test_references_parse_like_docker(image, registry, repository, tag, pinned) -> None:
    ref = parse_reference(image)

    assert (ref.registry, ref.repository, ref.tag) == (registry, repository, tag)
    if pinned:
        assert ref.pinned("sha256:" + "a" * 64) == pinned + "sha256:" + "a" * 64


def test_a_digest_reference_keeps_its_digest() -> None:
    ref = parse_reference("ubuntu@sha256:" + "b" * 64)

    assert ref.digest == "sha256:" + "b" * 64
    assert ref.tag is None
    assert ref.reference == ref.digest


@pytest.mark.parametrize(
    "image",
    ["UPPER/case", "ubuntu@sha256:short", "a/b:bad tag", "", "[::1/a/b:1", "ghcr.io:port/a/b", "ghcr.io?x.y/a/b"],
)
def test_bad_references_are_refused(image) -> None:
    with pytest.raises(RegistryError):
        parse_reference(image)


# --------------------------------------------------------------------------------------------------
# A fake registry (Docker Hub-like: a 401 with a Bearer challenge, then a token)
# --------------------------------------------------------------------------------------------------

CONFIG = {
    "os": "linux",
    "architecture": "amd64",
    "created": "2026-11-01T10:00:00Z",
    "config": {
        "Entrypoint": ["/entrypoint.sh"],
        "Cmd": ["python", "train.py"],
        "User": "1000",
        "WorkingDir": "/app",
        "Env": ["PATH=/usr/bin", "HF_HOME=/cache"],
        "Labels": {"org.opencontainers.image.source": "https://github.com/me/train"},
        "ExposedPorts": {"8888/tcp": {}},
    },
    "history": [
        {"created": "2026-11-01T09:00:00Z", "created_by": "/bin/sh -c #(nop) ADD file:abc in /"},
        {"created": "2026-11-01T09:30:00Z", "created_by": "RUN pip install torch", "empty_layer": False},
        {"created": "2026-11-01T10:00:00Z", "created_by": 'CMD ["python" "train.py"]', "empty_layer": True},
    ],
}
CONFIG_BYTES = json.dumps(CONFIG).encode()
CONFIG_DIGEST = "sha256:" + hashlib.sha256(CONFIG_BYTES).hexdigest()
MANIFEST = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": CONFIG_DIGEST, "size": 1},
    "layers": [{"digest": "sha256:" + "1" * 64, "size": 1000}, {"digest": "sha256:" + "2" * 64, "size": 2500}],
}
MANIFEST_BYTES = json.dumps(MANIFEST).encode()
MANIFEST_DIGEST = "sha256:" + hashlib.sha256(MANIFEST_BYTES).hexdigest()
INDEX = {
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.index.v1+json",
    "manifests": [
        {"digest": "sha256:" + "9" * 64, "platform": {"os": "linux", "architecture": "arm64"}},
        {"digest": MANIFEST_DIGEST, "platform": {"os": "linux", "architecture": "amd64"}},
    ],
}
INDEX_BYTES = json.dumps(INDEX).encode()
INDEX_DIGEST = "sha256:" + hashlib.sha256(INDEX_BYTES).hexdigest()


class Hub:
    """registry-1.docker.io and auth.docker.io for `library/ubuntu`, with blobs redirected to a CDN."""

    def __init__(self, *, blob_location: str = "https://cdn.example.net/blob") -> None:
        self.blob_location = blob_location
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if request.url.host == "auth.docker.io":
            assert request.url.params["scope"] == "repository:library/ubuntu:pull"
            return httpx.Response(200, json={"token": "anon-token"})
        if request.url.host == "cdn.example.net":
            assert "authorization" not in request.headers  # the registry's token never goes to storage
            return httpx.Response(200, stream=httpx.ByteStream(CONFIG_BYTES))
        if request.headers.get("authorization") != "Bearer anon-token":
            return httpx.Response(
                401,
                headers={
                    "www-authenticate": 'Bearer realm="https://auth.docker.io/token",service="registry.docker.io",'
                    'scope="repository:library/ubuntu:pull"'
                },
            )
        if url.endswith("/manifests/24.04") or url.endswith(f"/manifests/{INDEX_DIGEST}"):
            headers = {"docker-content-digest": INDEX_DIGEST, "content-type": INDEX["mediaType"]}
            return httpx.Response(200, headers=headers, content=b"" if request.method == "HEAD" else INDEX_BYTES)
        if url.endswith(f"/manifests/{MANIFEST_DIGEST}"):
            return httpx.Response(200, headers={"content-type": MANIFEST["mediaType"]}, content=MANIFEST_BYTES)
        if url.endswith(f"/blobs/{CONFIG_DIGEST}"):
            return httpx.Response(307, headers={"location": self.blob_location})
        return httpx.Response(404)


def _registry(hub, resolve=_public) -> LiveRegistry:
    return LiveRegistry(transport=httpx.MockTransport(hub), resolve=resolve)


def test_resolving_a_tag_uses_a_head_request_and_an_anonymous_token() -> None:
    hub = Hub()

    digest = _registry(hub).resolve_digest("ubuntu:24.04")

    assert digest == INDEX_DIGEST
    manifest_requests = [r for r in hub.requests if "/manifests/" in str(r.url)]
    assert {r.method for r in manifest_requests} == {"HEAD"}  # Docker Hub doesn't count HEADs against pull limits
    assert manifest_requests[0].url.host == "registry-1.docker.io"


def test_inspecting_reads_the_amd64_config_through_a_redirect() -> None:
    details = _registry(Hub()).inspect("ubuntu:24.04")

    assert details.digest == INDEX_DIGEST
    assert details.platform_digest == MANIFEST_DIGEST
    assert details.platform == "linux/amd64"
    assert details.entrypoint == ["/entrypoint.sh"]
    assert details.cmd == ["python", "train.py"]
    assert details.user == "1000"
    assert details.env == ["PATH=/usr/bin", "HF_HOME=/cache"]
    assert details.labels["org.opencontainers.image.source"] == "https://github.com/me/train"
    assert details.exposed_ports == ["8888/tcp"]
    assert details.size_bytes == 3500 and details.layers == 2
    assert [step.created_by for step in details.history][1] == "RUN pip install torch"
    assert details.history[2].empty_layer is True


def test_details_round_trip_through_json() -> None:
    from krater.registry import ImageDetails

    details = _registry(Hub()).inspect("ubuntu:24.04")

    assert ImageDetails.from_json(json.loads(json.dumps(details.to_json()))) == details


def test_an_unknown_image_says_so() -> None:
    with pytest.raises(ImageUnavailable, match="has no library/ubuntu:nope"):
        _registry(Hub()).resolve_digest("ubuntu:nope")


def _ghcr(manifest_status: int, *, token_status: int = 200) -> LiveRegistry:
    """ghcr.io: a Bearer challenge, an anonymous token, then `manifest_status` for every manifest."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(token_status, json={"token": "anon"} if token_status == 200 else {})
        if request.headers.get("authorization") != "Bearer anon":
            challenge = 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:you/train:pull"'
            return httpx.Response(401, headers={"www-authenticate": challenge})
        return httpx.Response(manifest_status, json={"errors": [{"code": "DENIED"}]})

    return LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public)


@pytest.mark.parametrize(
    ("manifest_status", "token_status"),
    [(403, 200), (401, 200), (404, 200), (200, 403), (200, 401)],
)
def test_an_image_no_one_can_pull_anonymously_is_unavailable(manifest_status, token_status) -> None:
    """Production, 2026-11-12: `ghcr.io/you/train:v1.`, the guide's example with a full stop after it."""
    with pytest.raises(ImageUnavailable):
        _ghcr(manifest_status, token_status=token_status).resolve_digest("ghcr.io/you/train:v1.")


@pytest.mark.parametrize(("manifest_status", "token_status"), [(429, 200), (500, 200), (503, 200), (200, 500)])
def test_a_registry_that_cant_say_isnt_a_missing_image(manifest_status, token_status) -> None:
    with pytest.raises(RegistryError) as caught:
        _ghcr(manifest_status, token_status=token_status).resolve_digest("ghcr.io/you/train:v1")
    assert not isinstance(caught.value, ImageUnavailable)


def test_an_expired_token_is_replaced_rather_than_taken_for_a_refusal() -> None:
    """The app keeps one LiveRegistry, and with it the tokens it got: one expires while the image is still there."""
    registry = _registry(Hub())
    registry.resolve_digest("ubuntu:24.04")
    registry._tokens[("registry-1.docker.io", "library/ubuntu")] = "expired"

    assert registry.resolve_digest("ubuntu:24.04") == INDEX_DIGEST


# --------------------------------------------------------------------------------------------------
# Hosts Krater must not reach
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "image",
    [
        "127.0.0.1:5000/x",
        "10.1.2.3/team/app",
        "[::1]:5000/x",
        "localhost:5000/x",
        "169.254.169.254/latest",
        "registry.internal/app",
    ],
)
def test_private_and_local_registries_are_refused_before_any_request(image) -> None:
    hub = Hub()

    with pytest.raises((UnsafeHostError, RegistryError)):
        _registry(hub).resolve_digest(image)

    assert hub.requests == []


def test_a_name_that_resolves_to_a_private_address_is_refused() -> None:
    hub = Hub()

    with pytest.raises(UnsafeHostError):
        _registry(hub, resolve=lambda host: ["192.168.1.20"]).resolve_digest("ghcr.io/me/train:v3")

    assert hub.requests == []


def test_a_redirect_to_the_metadata_address_is_refused() -> None:
    hub = Hub(blob_location="http://169.254.169.254/latest/meta-data/")

    with pytest.raises(UnsafeHostError):
        _registry(hub).inspect("ubuntu:24.04")

    assert all(r.url.host != "169.254.169.254" for r in hub.requests)


def test_a_redirect_to_a_private_name_is_refused() -> None:
    hub = Hub(blob_location="https://storage.corp.example/blob")

    def resolve(host: str) -> list[str]:
        return ["10.0.0.8"] if host == "storage.corp.example" else [PUBLIC]

    with pytest.raises(UnsafeHostError):
        _registry(hub, resolve=resolve).inspect("ubuntu:24.04")


def test_a_token_realm_over_plain_http_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, headers={"www-authenticate": 'Bearer realm="http://auth.example.net/token"'})

    with pytest.raises(UnsafeHostError):
        LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public).resolve_digest("ghcr.io/me/x:1")


def test_an_oversized_answer_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (2 << 20))

    with pytest.raises(RegistryError, match="too big"):
        LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public).inspect("ghcr.io/me/x:1")


# --------------------------------------------------------------------------------------------------
# Reading an image whole, to copy it
# --------------------------------------------------------------------------------------------------

CONFIG_BLOB = Blob(CONFIG_DIGEST, len(CONFIG_BYTES))
FAR = time.monotonic() + 10**6


def test_an_images_manifests_come_back_byte_for_byte_with_their_blobs() -> None:
    image = _registry(Hub()).pull_manifests(f"ubuntu@{INDEX_DIGEST}")

    assert [(each.digest, each.media_type, each.body) for each in image.manifests] == [
        (INDEX_DIGEST, INDEX["mediaType"], INDEX_BYTES),
        (MANIFEST_DIGEST, MANIFEST["mediaType"], MANIFEST_BYTES),
    ]
    assert [each.digest for each in image.blobs] == [
        CONFIG_DIGEST,
        "sha256:" + "1" * 64,
        "sha256:" + "2" * 64,
    ]


def test_the_platforms_attestations_come_along_and_no_other_platforms() -> None:
    """Docker 29 reads them during a pull, and the pull fails without them (seen 2026-12-21)."""
    layer = {"digest": "sha256:" + "7" * 64, "size": 7}
    attestation = json.dumps({**MANIFEST, "config": {"digest": "sha256:" + "6" * 64, "size": 6}, "layers": [layer]})
    unknown = {"os": "unknown", "architecture": "unknown"}

    def entry(digest: str, platform: str) -> dict:
        return {"digest": digest, "platform": unknown, "annotations": {"vnd.docker.reference.digest": platform}}

    digest = "sha256:" + hashlib.sha256(attestation.encode()).hexdigest()
    entries = [*INDEX["manifests"], entry(digest, MANIFEST_DIGEST), entry("sha256:" + "8" * 64, "sha256:" + "9" * 64)]
    index = json.dumps({**INDEX, "manifests": entries})
    bodies = {"sha256:" + hashlib.sha256(each.encode()).hexdigest(): each for each in (index, attestation)}
    bodies[MANIFEST_DIGEST] = MANIFEST_BYTES.decode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[str(request.url).rsplit("/", 1)[1]].encode())

    registry = LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public)
    pulled = registry.pull_manifests(f"ghcr.io/me/x@{next(iter(bodies))}")

    assert [each.digest for each in pulled.manifests] == [next(iter(bodies)), MANIFEST_DIGEST, digest]
    assert [each.size for each in pulled.blobs] == [1, 1000, 2500, 6, 7]


def test_an_image_without_an_index_has_one_manifest() -> None:
    image = _registry(Hub()).pull_manifests(f"ubuntu@{MANIFEST_DIGEST}")
    assert [each.digest for each in image.manifests] == [MANIFEST_DIGEST]


def test_only_a_pinned_image_is_copied() -> None:
    with pytest.raises(RegistryError, match="digest"):
        _registry(Hub()).pull_manifests("ubuntu:24.04")


def _serving(manifest: dict) -> tuple[LiveRegistry, str]:
    body = json.dumps(manifest).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    image = f"ghcr.io/me/x@sha256:{hashlib.sha256(body).hexdigest()}"
    return LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public), image


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"layers": [{"digest": "sha256:" + "1" * 64, "size": 1, "urls": ["https://x"]}]}, "doesn't hold"),
        ({"layers": [{"digest": "../../etc", "size": 1}]}, "can't read"),
        ({"layers": [{"digest": "sha256:" + "1" * 64, "size": "1"}]}, "can't read"),
        ({"layers": [{"digest": "sha256:" + "1" * 64, "size": -1}]}, "can't read"),
        ({"layers": [{"digest": f"sha256:{n:064x}", "size": 1} for n in range(128)]}, "more than 127"),
        ({"config": None}, "can't read"),
        ({"mediaType": "text/html"}, "kind"),
    ],
)
def test_an_image_krater_cant_copy_whole_is_refused(change, says) -> None:
    registry, image = _serving(MANIFEST | change)
    with pytest.raises(RegistryError, match=says):
        registry.pull_manifests(image)


def test_a_blob_is_downloaded_through_its_redirect_without_the_registrys_token(tmp_path) -> None:
    path = tmp_path / "blob"
    _registry(Hub()).download_blob(f"ubuntu@{INDEX_DIGEST}", CONFIG_BLOB, str(path), deadline=FAR)
    assert path.read_bytes() == CONFIG_BYTES


@pytest.mark.parametrize("size", [len(CONFIG_BYTES) - 1, len(CONFIG_BYTES) + 1])
def test_a_blob_of_another_size_is_refused(tmp_path, size) -> None:
    with pytest.raises(RegistryError):
        _registry(Hub()).download_blob(
            f"ubuntu@{INDEX_DIGEST}", Blob(CONFIG_DIGEST, size), str(tmp_path / "b"), deadline=FAR
        )


def test_a_blob_with_other_bytes_is_refused(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b"x" * len(CONFIG_BYTES)))

    registry = LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public)
    with pytest.raises(RegistryError, match="digest"):
        registry.download_blob(f"ghcr.io/me/x@{INDEX_DIGEST}", CONFIG_BLOB, str(tmp_path / "b"), deadline=FAR)


def test_a_slow_blob_stops_at_the_deadline(tmp_path) -> None:
    with pytest.raises(RegistryError, match="too long"):
        _registry(Hub()).download_blob(f"ubuntu@{INDEX_DIGEST}", CONFIG_BLOB, str(tmp_path / "b"), deadline=0)


@pytest.mark.parametrize(
    "target", ["http://cdn.example.net/blob", "https://169.254.169.254/latest", "https://10.0.0.8/"]
)
def test_a_blobs_redirect_to_a_host_krater_must_not_reach_is_refused(tmp_path, target) -> None:
    hub = Hub(blob_location=target)
    with pytest.raises(UnsafeHostError):
        _registry(hub).download_blob(f"ubuntu@{INDEX_DIGEST}", CONFIG_BLOB, str(tmp_path / "b"), deadline=FAR)
    assert not (tmp_path / "b").exists()


# --------------------------------------------------------------------------------------------------
# The total time limit
# --------------------------------------------------------------------------------------------------


@contextlib.contextmanager
def _slow_server(head: bytes, rest: bytes, tls: ssl.SSLContext | None = None):
    """A server that sends `head`, then `rest` slowly and without end."""
    server = socket.create_server(("127.0.0.1", 0))

    def answer(conn: socket.socket) -> None:
        with contextlib.suppress(OSError), tls.wrap_socket(conn, server_side=True) if tls else conn as conn:
            conn.recv(65536)
            conn.sendall(head)
            while True:
                conn.sendall(rest)
                time.sleep(0.02)

    def serve() -> None:
        with contextlib.suppress(OSError):
            while True:
                threading.Thread(target=answer, args=(server.accept()[0],), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.getsockname()[1]}/"
    finally:
        server.close()


@pytest.mark.parametrize(
    ("head", "rest"),
    [(b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"), (b"HTTP/1.1 200 OK\r\n\r\n", b" ")],
    ids=["headers", "body"],
)
def test_a_request_ends_at_its_deadline(monkeypatch, head, rest) -> None:
    monkeypatch.setattr("krater.registry._require_public", lambda url, resolve: 1)
    began = time.monotonic()
    with _slow_server(head, rest) as url, pytest.raises(RegistryError, match="too long"):
        LiveRegistry()._send("GET", url, headers={}, limit=1000, deadline=began + 0.5)
    assert time.monotonic() - began < 5


@pytest.fixture(scope="module")
def certificate(tmp_path_factory) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("tls") / "server.pem"
    path.write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()) + cert.public_bytes(Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(path)
    return context


@pytest.mark.parametrize("stalls_in", ["handshake", "headers", "body"])
@pytest.mark.timed
def test_a_tls_request_ends_at_its_deadline(monkeypatch, certificate, stalls_in) -> None:
    monkeypatch.setattr("krater.registry._require_public", lambda url, resolve: 1)
    head, rest = {
        "handshake": (b"", b""),
        "headers": (b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"),
        "body": (b"HTTP/1.1 200 OK\r\n\r\n", b" "),
    }[stalls_in]
    monkeypatch.setattr("krater.registry.MIN_CONNECT_SECONDS", 1.0)  # which is what ends a handshake
    registry = LiveRegistry(transport=httpx.HTTPTransport(verify=False))
    began = time.monotonic()
    with (
        _slow_server(head, rest, None if stalls_in == "handshake" else certificate) as url,
        pytest.raises(RegistryError, match="too long"),
    ):
        registry._send("GET", url.replace("http:", "https:"), headers={}, limit=1000, deadline=began + 0.5)
    assert 0.4 < time.monotonic() - began < 2.5  # sooner than any timeout of one step


ASKING = pytest.mark.parametrize("question", ["resolve_digest", "inspect", "image_size"])


@ASKING
def test_redirects_and_the_token_share_one_limit(monkeypatch, question) -> None:
    monkeypatch.setattr("krater.registry.ANSWER_SECONDS", 0.5)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        time.sleep(0.2)
        if request.url.path == "/token":
            return httpx.Response(200, json={"token": "t"})
        if "authorization" not in request.headers:
            return httpx.Response(401, headers={"www-authenticate": 'Bearer realm="https://ghcr.io/token"'})
        return httpx.Response(307, headers={"location": str(request.url)})

    with pytest.raises(RegistryError, match="too long"):
        getattr(_registry(handler), question)("ghcr.io/me/x:1")
    assert len(seen) <= 3


@ASKING
def test_the_caller_stops_waiting_for_a_step_that_cant_be_ended(monkeypatch, question) -> None:
    monkeypatch.setattr("krater.registry.ANSWER_SECONDS", -0.8)  # the caller waits a second longer
    free = threading.Event()

    def resolve(host: str) -> list[str]:
        free.wait(10)
        return ["8.8.8.8"]

    registry = _registry(lambda request: httpx.Response(500), resolve=resolve)
    began = time.monotonic()
    with pytest.raises(RegistryError, match="too long"):
        getattr(registry, question)("ghcr.io/me/x:1")
    assert time.monotonic() - began < 5
    free.set()


class Clock:
    """`krater.registry`'s clock, and a registry whose every answer takes `seconds` of it."""

    def __init__(self, monkeypatch) -> None:
        self.now, self.seconds, self.seen = 1000.0, 0.0, []
        monkeypatch.setattr("krater.registry.time", SimpleNamespace(monotonic=lambda: self.now))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request.url.host)
        self.now += self.seconds
        if request.method == "GET":
            return httpx.Response(200, content=MANIFEST_BYTES)
        return httpx.Response(200, headers={"docker-content-digest": MANIFEST_DIGEST})

    def registry(self, *, pauses: bool = True) -> LiveRegistry:
        return LiveRegistry(transport=httpx.MockTransport(self), resolve=_public, pauses=pauses)


def test_a_registry_that_used_a_whole_question_is_left_alone_for_five_minutes(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = 20
    with pytest.raises(RegistryError, match="too long"):
        registry.resolve_digest("slow.example.com/a/x:1")
    clock.seconds = 0
    with pytest.raises(RegistryPaused) as refused:
        registry.resolve_digest("slow.example.com/b/y:1")  # another image there
    assert not isinstance(refused.value, ImageUnavailable)  # it says nothing about the image
    registry.resolve_digest("ghcr.io/me/x:1")  # another registry
    assert clock.seen == ["slow.example.com", "ghcr.io"]
    clock.now += 299
    with pytest.raises(RegistryPaused):
        registry.resolve_digest("slow.example.com/b/y:1")
    clock.now += 2
    assert registry.resolve_digest("slow.example.com/b/y:1") == MANIFEST_DIGEST


@pytest.mark.parametrize(
    ("seconds", "allowed"),
    [
        (10, 3),  # one stall doesn't pause it, nor do two
        (7.9, 4),
        (2.9, 200),  # quick answers never do
    ],
)
def test_a_registrys_time_adds_up(monkeypatch, seconds, allowed) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = seconds
    for _ in range(allowed):
        registry.resolve_digest("slow.example.com/a/x:1")
    if seconds > 3:
        with pytest.raises(RegistryPaused):
            registry.resolve_digest("slow.example.com/a/x:1")


def test_a_registrys_time_counts_for_five_minutes(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    for _ in range(5):
        clock.seconds = 10
        registry.resolve_digest("slow.example.com/a/x:1")
        clock.now += 300


def test_only_the_schedulers_registry_pauses(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry(pauses=False)
    clock.seconds = 19
    for _ in range(3):
        registry.resolve_digest("slow.example.com/a/x:1")
    assert scheduler_registry()._pauses and scheduler_registry() is scheduler_registry()
    assert not get_registry()._pauses


@pytest.mark.parametrize(
    "spelling", ["slow.example.com:443", "slow.example.com:0443", "slow.example.com.", "SLOW.example.com"]
)
def test_a_pause_is_for_the_host_however_it_is_written(monkeypatch, spelling) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = 19
    registry.resolve_digest(f"{spelling}/a/x:1")
    with pytest.raises(RegistryPaused):
        registry.resolve_digest("slow.example.com/a/x:1")


def test_a_hosts_other_ports_count_together_and_apart_from_the_usual_one(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = 19
    registry.resolve_digest("slow.example.com:444/a/x:1")
    clock.seconds = 0
    with pytest.raises(RegistryPaused):
        registry.resolve_digest("slow.example.com.:5000/a/x:1")
    assert registry.resolve_digest("slow.example.com/a/x:1") == MANIFEST_DIGEST


def test_docker_hub_answers_whatever_its_other_ports_do(monkeypatch) -> None:
    clock = Clock(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        clock.seconds = 20 if request.url.port == 444 else 0.2
        return clock(request)

    registry = LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public, pauses=True)
    for _ in range(30):  # passes, a minute apart
        with pytest.raises(RegistryError):
            registry.resolve_digest("registry-1.docker.io:444/a/b:1")
        assert registry.resolve_digest("ubuntu:24.04") == MANIFEST_DIGEST
        clock.now += 40


def test_the_size_after_a_digest_that_took_long_isnt_asked_in_a_pause(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = 19
    digest = registry.resolve_digest("slow.example.com/a/x:1")
    with pytest.raises(RegistryPaused):
        registry.image_size(f"slow.example.com/a/x@{digest}")


def test_the_size_of_the_image_just_found_is_still_asked(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = 9
    for _ in range(3):
        digest = registry.resolve_digest("slow.example.com/a/x:1")
    clock.seconds = 0
    assert registry.image_size(f"slow.example.com/a/x@{digest}") == 3500
    for again in (f"slow.example.com/a/x@{digest}", f"slow.example.com/a/x@{INDEX_DIGEST}"):
        with pytest.raises(RegistryPaused):
            registry.image_size(again)


def test_another_images_size_isnt_asked_in_a_pause(monkeypatch) -> None:
    clock = Clock(monkeypatch)
    registry = clock.registry()
    clock.seconds = 9
    for _ in range(3):
        registry.resolve_digest("slow.example.com/a/x:1")
    with pytest.raises(RegistryPaused):
        registry.image_size(f"slow.example.com/a/x@{INDEX_DIGEST}")


def test_a_hosts_addresses_share_the_time_left() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, headers={"docker-content-digest": INDEX_DIGEST})

    _registry(handler).resolve_digest("one.example.com/me/x:1")
    _registry(handler, resolve=lambda host: [PUBLIC] * 40).resolve_digest("many.example.com/me/x:1")
    _registry(handler, resolve=lambda host: [PUBLIC] * 16).resolve_digest("some.example.com/me/x:1")
    assert seen[0]["connect"] == seen[0]["read"] == 10
    assert seen[1]["connect"] == 1.5  # a minute in all at worst
    assert seen[1]["read"] == 10
    assert seen[2]["connect"] == 3  # and enough to agree on TLS


@pytest.mark.parametrize("status", [201, 203, 204, 206])
def test_only_a_200_is_an_answer(status) -> None:
    with pytest.raises(RegistryError, match=str(status)):
        _registry(lambda request: httpx.Response(status)).resolve_digest("ghcr.io/me/x:1")


@pytest.mark.parametrize("encoding", ["", " ", "identity", "Identity, identity", "identity, ,"])
def test_an_answer_that_isnt_really_encoded_is_read(encoding) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-encoding": encoding}, content=MANIFEST_BYTES)

    assert _registry(handler).image_size("ghcr.io/me/x:1") == 3500


@pytest.mark.parametrize("encoding", ["gzip", "GZIP, identity", "br", "gzip, gzip"])
def test_an_answer_in_an_encoding_krater_didnt_ask_for_is_refused_unread(encoding) -> None:
    class Unread(httpx.SyncByteStream):
        def __iter__(self):
            raise AssertionError("read")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"content-encoding": encoding}, stream=Unread())

    with pytest.raises(RegistryError, match="encoding"):
        _registry(handler).image_size("ghcr.io/me/x:1")


def test_an_encoded_error_still_counts_by_its_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, headers={"content-encoding": "br"}, stream=httpx.ByteStream(b"x"))

    with pytest.raises(ImageUnavailable):
        _registry(handler).image_size("ghcr.io/me/x:1")


def test_a_layer_ends_at_its_deadline_too(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("krater.registry._require_public", lambda url, resolve: 1)
    began = time.monotonic()
    with _slow_server(b"HTTP/1.1 200 OK\r\n\r\n", b" ") as url, pytest.raises(RegistryError, match="too long"):
        LiveRegistry()._download(url, {}, Blob(CONFIG_DIGEST, 1000), str(tmp_path / "b"), began + 0.5, lambda: None)
    assert time.monotonic() - began < 5


def test_an_image_with_more_attestations_than_krater_copies_is_refused() -> None:
    def entry(n: int) -> dict:
        return {"digest": f"sha256:{n:064x}", "annotations": {"vnd.docker.reference.digest": MANIFEST_DIGEST}}

    index = json.dumps({**INDEX, "manifests": [*INDEX["manifests"], *map(entry, range(5))]}).encode()
    digest = "sha256:" + hashlib.sha256(index).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=index if request.url.path.endswith(digest) else MANIFEST_BYTES)

    with pytest.raises(RegistryError, match="more than 4 attestations"):
        _registry(handler).pull_manifests(f"ghcr.io/me/x@{digest}")


def test_a_download_ends_when_its_caller_says_so(tmp_path) -> None:
    class Stop(Exception):
        pass

    def going() -> None:
        raise Stop

    with pytest.raises(Stop):
        _registry(Hub()).download_blob(
            f"ubuntu@{INDEX_DIGEST}", CONFIG_BLOB, str(tmp_path / "b"), deadline=FAR, going=going
        )


@contextlib.contextmanager
def _egress_proxy(far: str):
    """Krater's own egress proxy, with every name public and every connection really going to the server at `far`."""
    host, port = far.removeprefix("http://").rstrip("/").split(":")
    asked: list[tuple[str, int]] = []
    loop, address = asyncio.new_event_loop(), []
    ready = threading.Event()

    async def resolve(name: str) -> list[str]:
        return ["93.184.216.34"]

    async def connect(name: str, number: int):
        asked.append((name, number))
        return await asyncio.open_connection(host, int(port))

    async def start() -> None:
        server = await asyncio.start_server(EgressProxy(resolve=resolve, connect=connect).serve, "127.0.0.1", 0)
        address.append(server.sockets[0].getsockname()[1])
        ready.set()

    def run() -> None:
        loop.create_task(start())
        loop.run_forever()
        left = asyncio.all_tasks(loop)
        for task in left:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
        loop.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5)
    try:
        yield f"http://127.0.0.1:{address[0]}", asked
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)


@pytest.fixture
def any_certificate(monkeypatch) -> None:
    client = httpx.Client
    monkeypatch.setattr("krater.registry.httpx.Client", lambda **kwargs: client(verify=False, **kwargs))


def test_a_layer_comes_through_the_egress_proxy(any_certificate, certificate, tmp_path) -> None:
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(CONFIG_BYTES)}\r\n\r\n".encode() + CONFIG_BYTES
    path = tmp_path / "b"
    with _slow_server(head, b"", certificate) as far, _egress_proxy(far) as (proxy, asked):
        registry = LiveRegistry(resolve=None, proxy=proxy)
        registry.download_blob(f"ghcr.io/me/x@{INDEX_DIGEST}", CONFIG_BLOB, str(path), deadline=time.monotonic() + 20)
    assert path.read_bytes() == CONFIG_BYTES
    assert asked == [("93.184.216.34", 443)]


@pytest.mark.skipif(os.name == "nt", reason="on Windows, shutting a socket down doesn't wake its reader")
def test_a_layer_through_the_egress_proxy_ends_at_its_deadline_too(any_certificate, certificate, tmp_path) -> None:
    # No bytes after the headers: only the timer that shuts the connection down can end it this soon.
    began = time.monotonic()
    with (
        _slow_server(b"HTTP/1.1 200 OK\r\n\r\n", b"", certificate) as far,
        _egress_proxy(far) as (proxy, _),
        pytest.raises(RegistryError, match="too long"),
    ):
        LiveRegistry(resolve=None, proxy=proxy).download_blob(
            f"ghcr.io/me/x@{INDEX_DIGEST}", CONFIG_BLOB, str(tmp_path / "b"), deadline=began + 1
        )
    assert time.monotonic() - began < 5


# --------------------------------------------------------------------------------------------------
# Answers Krater can't read
# --------------------------------------------------------------------------------------------------


def _serve(manifest: object, config: object = CONFIG) -> LiveRegistry:
    """A registry with one image: `manifest`, whose config is `config`."""
    config_body = json.dumps(config).encode()
    if isinstance(manifest, dict) and "config" in manifest:
        manifest = {**manifest, "config": {"digest": "sha256:" + hashlib.sha256(config_body).hexdigest()}}
    body = json.dumps(manifest).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=config_body if "/blobs/" in request.url.path else body)

    return LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public)


def _layers(*layers: object) -> dict:
    return {**MANIFEST, "layers": list(layers)}


@pytest.mark.parametrize("question", ["image_size", "inspect"])
@pytest.mark.parametrize(
    "manifest",
    [
        [],
        "text",
        None,
        7,
        _layers({"size": "x"}),
        _layers({"size": "12"}),
        _layers({"size": None}),
        _layers({"size": 1.5}),
        _layers({"size": True}),
        _layers({"size": -1}),
        _layers({"size": 10**30}),
        _layers({"size": 6 * 10**11}, {"size": 6 * 10**11}),
        _layers("layer"),
        {**MANIFEST, "layers": 5},
        {**MANIFEST, "mediaType": ["a"]},
        {**INDEX, "manifests": 5},
        {**INDEX, "manifests": [{"platform": {"os": "linux", "architecture": "amd64"}}]},
        {**INDEX, "manifests": [{"digest": "../x", "platform": {"os": "linux", "architecture": "amd64"}}]},
    ],
    ids=str,
)
def test_a_manifest_krater_cant_read_is_a_registry_error(manifest, question) -> None:
    with pytest.raises(RegistryError) as refused:
        getattr(_serve(manifest), question)("ghcr.io/me/x:1")
    assert not isinstance(refused.value, ImageUnavailable)  # it says nothing about the image


@pytest.mark.parametrize("config", [[], "text", None, {"config": ["a"]}, {"config": 5}, {"history": 5}], ids=str)
def test_a_config_krater_cant_read_is_a_registry_error(config) -> None:
    with pytest.raises(RegistryError):
        _serve(MANIFEST, config).inspect("ghcr.io/me/x:1")


def test_odd_values_in_a_config_are_left_out() -> None:
    config = {**CONFIG, "created": 5, "config": {"User": ["a"], "WorkingDir": {}}, "history": ["a", {"created": 1}]}
    details = _serve(MANIFEST, config).inspect("ghcr.io/me/x:1")
    assert (details.created, details.user, details.working_dir) == (None, None, None)
    assert [step.created for step in details.history] == [None]


def test_index_entries_krater_cant_read_are_skipped() -> None:
    odd = ["text", 5, None, {}, {"platform": None}, {"platform": "linux"}, {"platform": {"os": ["linux"]}}]
    index = json.dumps({**INDEX, "manifests": [*odd, *INDEX["manifests"]]}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=MANIFEST_BYTES if "@" in str(request.url) or "sha256" in str(request.url) else index
        )

    registry = LiveRegistry(transport=httpx.MockTransport(handler), resolve=_public)
    assert registry.image_size("ghcr.io/me/x:1") == 3500


def test_a_platform_name_krater_cant_read_isnt_repeated() -> None:
    entries = [
        {"platform": {"os": "a\x00b", "architecture": "c"}},
        {"platform": {"os": "linux", "architecture": "arm64"}},
    ]
    with pytest.raises(WrongPlatform, match="only for linux/arm64, and"):
        _serve({**INDEX, "manifests": entries}).image_size("ghcr.io/me/x:1")


@pytest.mark.parametrize("host", ["a" * 64 + ".example.com", "a..example.com"])
def test_a_name_that_cant_be_a_host_is_a_registry_error(host) -> None:
    with pytest.raises(RegistryError, match="resolve"):
        LiveRegistry().resolve_digest(f"{host}/me/x:1")


def test_whatever_goes_wrong_is_a_registry_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise OverflowError("port must be 0-65535")

    with pytest.raises(RegistryError, match="OverflowError"):
        _registry(handler).resolve_digest("ghcr.io:99999/me/x:1")


def test_the_shared_client_checks_addresses_whatever_the_settings_say(monkeypatch) -> None:
    # The portal's client: a setting meant for the import worker must not turn its check off.
    monkeypatch.setattr(get_settings(), "compute_image_egress_guarded", True)
    monkeypatch.setattr(get_settings(), "compute_image_egress_proxy", "http://egress-proxy:3128")
    monkeypatch.setattr(registry_module, "_live", None)
    monkeypatch.setattr(registry_module.socket, "getaddrinfo", lambda *_, **__: [(0, 0, 0, "", ("10.0.0.5", 443))])
    with pytest.raises(UnsafeHostError):
        registry_module.get_registry().check_host("registry.example.com/me/x:1")


def test_behind_the_egress_proxy_requests_go_through_it() -> None:
    with patch("krater.registry.httpx.Client") as client:
        registry_module.registry_behind_proxy.__wrapped__("http://egress-proxy:3128")
    assert client.call_args.kwargs["proxy"] == "http://egress-proxy:3128"


def test_behind_the_egress_proxy_names_are_left_to_it_and_addresses_are_not() -> None:
    registry = _registry(lambda request: httpx.Response(200), resolve=None)
    registry.check_host("ghcr.io/me/train:v3")
    for image in ("169.254.169.254/me/x:1", "localhost/me/x:1", "db.internal/me/x:1"):
        with pytest.raises(UnsafeHostError):
            registry.check_host(image)
