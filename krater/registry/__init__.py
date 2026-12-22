"""Container registries: the only code that knows how to talk to one.

Members name a public image (`ghcr.io/me/train:v3`, `ubuntu:24.04`) and the rented machine pulls it. Krater asks the
image's registry for two things, through the Docker Registry HTTP API v2 with an anonymous token:

- `resolve_digest`: what the tag points to now (`sha256:...`), by a HEAD request, which Docker Hub doesn't count
  against its pull limit. The scheduler records it on each machine and, with `KRATER_COMPUTE_PIN_IMAGE_DIGEST`,
  launches that exact digest (`docs/compute/images.md`).
- `inspect`: an image's config for the admin images page: entrypoint, command, user, environment, labels, the build
  history (the Dockerfile steps) and the layer sizes, for the linux/amd64 image Vast runs.
- `image_size`: the linux/amd64 image's compressed size, from its manifest alone, which a host downloads before the
  container starts: the scheduler prices the pull and its time (`krater.compute.pull`).

An image reference can name any host, and Krater runs where it can reach internal services, so every request (the
registry, its token server, and every redirect, such as a blob's to a CDN) goes only over HTTPS to a host whose every
address is public (`_require_public`). Redirects are followed here, one at a time, never by httpx. Responses are
size-capped, and each question ends within `ANSWER_SECONDS` in all. Private registries (that need a login) aren't
supported: Krater has no credentials for them, and neither does the machine.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

logger = logging.getLogger(__name__)

DOCKER_HUB = "docker.io"
DOCKER_HUB_API = "registry-1.docker.io"

MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_INDEX_TYPES = {MANIFEST_TYPES[0], MANIFEST_TYPES[1]}
#: Vast's machines.
PLATFORM = ("linux", "amd64")

#: For each connection attempt and each read.
TIMEOUT_SECONDS = 10.0
#: For one question in all: every request it takes, with their redirects and the token.
ANSWER_SECONDS = 20.0
#: For one attempt to connect or to agree on TLS, when a host has many addresses and little time is left for each.
MIN_CONNECT_SECONDS = 3.0
#: The scheduler asks on every pass. A registry that cost it `PAUSE_COST_SECONDS` in the last `PAUSE_SECONDS`, counting
#: only the time over `QUICK_SECONDS` of each question, isn't asked for the next `PAUSE_SECONDS`. Known limit: nothing
#: bounds what a whole pass waits, so many registries, or many answers just under `QUICK_SECONDS`, still add up.
QUICK_SECONDS = 3.0
PAUSE_COST_SECONDS = 15.0
PAUSE_SECONDS = 300.0
#: The size question after a digest that took less than this is asked in a pause too: its machine is about to be rented.
PROMPT_DIGEST_SECONDS = 10.0
#: The compressed layers of one image.
MAX_IMAGE_BYTES = 10**12
MAX_MANIFEST_BYTES = 1 << 20
MAX_CONFIG_BYTES = 8 << 20
MAX_TOKEN_BYTES = 64 << 10
MAX_REDIRECTS = 5
#: Docker allows at most 127 layers; the config is one more.
MAX_BLOBS = 128
#: BuildKit writes one attestation manifest for each platform.
MAX_ATTESTATIONS = 4

_HOST_RE = re.compile(r"^([a-z0-9][a-z0-9.-]*|\[[0-9a-f:.]+\])(?::([0-9]{1,5}))?\Z")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMPONENT_RE = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


class RegistryError(Exception):
    """The registry couldn't be asked, or refused, or answered with something Krater can't read. The message is for
    an admin."""


class ImageUnavailable(RegistryError):
    """The registry answered, and won't give the image to anyone who doesn't sign in: it (or its tag) doesn't exist,
    or it's private. A machine pulls anonymously, so it would be refused too. Anything else (a registry Krater can't
    reach, rate limits, odd answers) stays a plain RegistryError: it says nothing about the image."""


class WrongPlatform(ImageUnavailable):
    """The image has no linux/amd64 version, so no machine Vast rents could run it."""


class RegistryPaused(RegistryError):
    """Krater didn't ask: the registry was slow a moment ago. It says nothing about the image."""


class UnsafeHostError(RegistryError):
    """A request would go to a host Krater must not reach (not HTTPS, or a private, loopback or link-local address)."""


@dataclass(frozen=True)
class ImageRef:
    """A parsed image reference. `registry` is the host as written (`docker.io` when none is); `tag` is `latest` when
    neither a tag nor a digest is given."""

    registry: str
    repository: str
    tag: str | None
    digest: str | None

    @property
    def api_host(self) -> str:
        return DOCKER_HUB_API if self.registry == DOCKER_HUB else self.registry

    @property
    def reference(self) -> str:
        """What to ask the registry for: the digest if there is one, else the tag."""
        return self.digest or self.tag or "latest"

    @property
    def pause_key(self) -> tuple[str, bool]:
        """What a pause is for: the host, however the reference spells it, and whether it's at the usual port. All its
        other ports count as one, apart from the usual one, so that they say nothing about the registry there."""
        host, port = _HOST_RE.match(self.api_host).groups()
        return host.rstrip("."), port is None or int(port) == 443

    def pinned(self, digest: str) -> str:
        """This image at exactly `digest`, as a machine pulls it: `ubuntu@sha256:...`, `ghcr.io/me/x@sha256:...`."""
        if not _DIGEST_RE.match(digest):
            raise ValueError(f"not a sha256 digest: {digest!r}")
        hub = self.registry == DOCKER_HUB
        name = self.repository.removeprefix("library/") if hub else f"{self.registry}/{self.repository}"
        return f"{name}@{digest}"


def parse_reference(image: str) -> ImageRef:
    """Parse `image` the way Docker does. Raises `RegistryError` for one Krater can't use."""
    rest = image.strip()
    digest = None
    if "@" in rest:
        rest, digest = rest.split("@", 1)
        if not _DIGEST_RE.match(digest):
            raise RegistryError(f"{image!r} has a digest Krater can't read (it must be sha256:<64 hex>).")
    tag = None
    last = rest.rsplit("/", 1)[-1]
    if ":" in last:
        rest, tag = rest.rsplit(":", 1)
        if not _TAG_RE.match(tag):
            raise RegistryError(f"{image!r} has a tag Krater can't read.")
    parts = rest.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        registry, path = parts[0], parts[1:]
    else:
        registry, path = DOCKER_HUB, parts
    registry = registry.lower()
    if not _HOST_RE.match(registry):
        raise RegistryError(f"{image!r} names a registry Krater can't read.")
    if registry in ("index.docker.io", "registry-1.docker.io"):
        registry = DOCKER_HUB
    if registry == DOCKER_HUB and len(path) == 1:
        path = ["library", *path]
    if not path or not all(_COMPONENT_RE.match(each) for each in path):
        raise RegistryError(f"{image!r} isn't an image name Krater can read.")
    if tag is None and digest is None:
        tag = "latest"
    return ImageRef(registry=registry, repository="/".join(path), tag=tag, digest=digest)


@dataclass(frozen=True)
class HistoryStep:
    created: str | None
    created_by: str
    empty_layer: bool


@dataclass(frozen=True)
class ImageDetails:
    """What `inspect` found, for the linux/amd64 image. `digest` is the manifest digest asked for (the index's, for a
    multi-platform image); `platform_digest` is the linux/amd64 manifest's when that differs."""

    digest: str
    platform_digest: str | None
    platform: str
    created: str | None
    size_bytes: int
    layers: int
    entrypoint: list[str] = field(default_factory=list)
    cmd: list[str] = field(default_factory=list)
    user: str | None = None
    working_dir: str | None = None
    env: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    exposed_ports: list[str] = field(default_factory=list)
    history: list[HistoryStep] = field(default_factory=list)

    def to_json(self) -> dict:
        data = {key: getattr(self, key) for key in self.__dataclass_fields__ if key != "history"}
        data["history"] = [step.__dict__ for step in self.history]
        return data

    @classmethod
    def from_json(cls, data: dict) -> ImageDetails:
        steps = [HistoryStep(**step) for step in data.get("history", [])]
        return cls(**{**{key: value for key, value in data.items() if key != "history"}, "history": steps})


class Registry(Protocol):
    def resolve_digest(self, image: str) -> str: ...

    def inspect(self, image: str) -> ImageDetails: ...

    def image_size(self, image: str) -> int: ...

    def check_host(self, image: str) -> None:
        """Raise `UnsafeHostError` when `image`'s registry is a host Krater must not reach, without asking it anything:
        for a tool that fetches the image itself (`krater.compute.image_import`)."""
        ...

    def pull_manifests(self, image: str) -> PulledImage:
        """The exact manifests a linux/amd64 machine reads for `image` (pinned by digest), and the blobs they name."""
        ...

    def download_blob(
        self, image: str, blob: Blob, path: str, *, deadline: float, going: Callable[[], None] = lambda: None
    ) -> None:
        """Write one of `image`'s blobs to `path`, checked against its digest and size. `deadline` is a
        `time.monotonic()` value. `going` runs at each piece, and what it raises ends the download."""
        ...


Resolver = Callable[[str], list[str]]

_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


@dataclass(frozen=True)
class Blob:
    digest: str
    size: int


@dataclass(frozen=True)
class PulledManifest:
    digest: str
    media_type: str
    body: bytes


@dataclass(frozen=True)
class PulledImage:
    """What `docker pull` on a linux/amd64 machine fetches. `manifests` starts with the one the image's digest names:
    the index of a multi-platform image, followed by its linux/amd64 manifest and that one's attestations."""

    manifests: list[PulledManifest]
    blobs: list[Blob]

    @property
    def platform(self) -> PulledManifest:
        """The linux/amd64 manifest."""
        return (self.manifests[1:] or self.manifests)[0]


def _system_resolve(host: str) -> list[str]:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except (OSError, UnicodeError) as exc:  # UnicodeError: a name that can't be one, as with a label that is too long
        raise RegistryError(f"{host} doesn't resolve: {exc}") from None


def is_public(address: str) -> bool:
    """Whether an IP address is one Krater may connect to for a member's image. An IPv6 address that stands for an
    IPv4 one (mapped, NAT64, 6to4) is as public as that one."""
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour
        if ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(str(inner))
    return ip.is_global and not ip.is_multicast


def _require_public(url: str, resolve: Resolver | None) -> int:
    """Refuse a URL that isn't HTTPS, has odd parts, or whose host has any address that isn't public. (DNS could still
    change between this check and the connection; that would need control of the registry's DNS.) With no `resolve`,
    names are left to the egress proxy, which checks the address it connects to (`krater.egress_proxy`). Returns how
    many addresses there are to connect to: one, the proxy's, without `resolve`."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise UnsafeHostError(f"Krater only talks to registries over HTTPS, not {parts.scheme or 'no scheme'}.")
    if parts.username or parts.password or not parts.hostname:
        raise UnsafeHostError("That registry address isn't one Krater will use.")
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise UnsafeHostError(f"{host} is a local name.") from None
        if resolve is None:
            return 1
        addresses = resolve(host)
    if not addresses or not all(is_public(address) for address in addresses):
        raise UnsafeHostError(f"{host} isn't a public address, so Krater won't connect to it.")
    return len(addresses)


def _bearer_challenge(header: str) -> dict[str, str] | None:
    scheme, _, rest = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return {key.lower(): value for key, value in re.findall(r'(\w+)="([^"]*)"', rest)}


def _in_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise RegistryError("The registry took too long to answer.")


class LiveRegistry:
    """The registries on the internet, anonymously. With `pauses`, a registry that costs too much time is left alone
    for a while (`RegistryPaused`): for the scheduler, where one slow registry holds up every project. A member who
    waits for a slow registry holds up only themselves. `transport` is for tests; `resolve` is None behind
    the egress proxy (`_require_public`)."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        resolve: Resolver | None = _system_resolve,
        proxy: str | None = None,
        timeout: float = TIMEOUT_SECONDS,
        pauses: bool = False,
    ) -> None:
        self._resolve = resolve
        self._timeout = timeout
        # A connection for each request: `_open` can end only one it saw being made.
        limits = httpx.Limits(max_keepalive_connections=0)
        self._http = httpx.Client(
            transport=transport, proxy=proxy, timeout=timeout, follow_redirects=False, limits=limits
        )
        self._tokens: dict[tuple[str, str], str] = {}
        self._pauses = pauses
        self._lock = threading.Lock()  # for the three below, whose times are `time.monotonic`
        #: By `ImageRef.pause_key`, each question that wasn't quick: when it ended, and its time over `QUICK_SECONDS`.
        self._slow: dict[tuple[str, bool], list[tuple[float, float]]] = {}
        #: By the same, until when not to ask it.
        self._paused: dict[tuple[str, bool], float] = {}
        #: The last digest found, and where. The scheduler asks for that image's size next.
        self._found: tuple[tuple[str, bool], str] | None = None

    def close(self) -> None:
        self._http.close()

    def check_host(self, image: str) -> None:
        _require_public(f"https://{parse_reference(image).api_host}/v2/", self._resolve)

    # --- requests -------------------------------------------------------------------------------------------------

    def _ask[T](self, ref: ImageRef, question: Callable[[float], T]) -> T:
        """Answer `question(deadline)` within `ANSWER_SECONDS`. It runs in a thread of its own, so that the
        caller stops waiting then whatever the request is doing (a name lookup, for one, can't be ended). Whatever
        goes wrong is a `RegistryError`: what a registry sends can have any shape, and callers handle only that."""
        began = time.monotonic()
        self._refuse_paused(ref, began)
        deadline = began + ANSWER_SECONDS
        answer: Future[T] = Future()

        def work() -> None:
            try:
                answer.set_result(question(deadline))
            except RegistryError as exc:
                answer.set_exception(exc)
            except BaseException as exc:
                logger.warning("krater.registry: couldn't read an answer of %s", ref.registry, exc_info=exc)
                problem = RegistryError(f"{ref.registry}'s answer isn't one Krater can read ({type(exc).__name__}).")
                answer.set_exception(problem)

        threading.Thread(target=work, name="registry", daemon=True).start()
        try:
            return answer.result(timeout=ANSWER_SECONDS + 1)  # the requests end themselves at the deadline
        except TimeoutError:
            raise RegistryError("The registry took too long to answer.") from None
        finally:
            self._count_time(ref, began, time.monotonic())

    def _refuse_paused(self, ref: ImageRef, now: float) -> None:
        with self._lock:
            follows, self._found = self._found == (ref.pause_key, ref.digest), None
            if self._paused.get(ref.pause_key, now) > now and not follows:
                raise RegistryPaused(f"{ref.registry} was too slow; Krater will ask it again in a few minutes.")

    def _count_time(self, ref: ImageRef, began: float, now: float) -> None:
        over = now - began - QUICK_SECONDS
        if not self._pauses or over <= 0:
            return
        with self._lock:
            self._paused = {host: until for host, until in self._paused.items() if until > now}
            recent = {
                host: [each for each in slow if each[0] > now - PAUSE_SECONDS] for host, slow in self._slow.items()
            }
            self._slow = {host: slow for host, slow in recent.items() if slow}
            slow = self._slow.setdefault(ref.pause_key, [])
            slow.append((now, over))
            if sum(each for _, each in slow) >= PAUSE_COST_SECONDS:
                self._paused[ref.pause_key] = now + PAUSE_SECONDS

    @contextlib.contextmanager
    def _open(
        self, method: str, url: str, headers: dict[str, str], deadline: float, addresses: int
    ) -> Iterator[httpx.Response]:
        """One request that ends at `deadline` (`time.monotonic`), when a timer shuts its connection down. Until the
        connection is ready (TLS included), only the connect timeout ends it: the host's `addresses` share the time
        left, each with enough for a normal connection. At worst that takes about a minute, in `_ask`'s thread. The
        caller checks the time as it reads the body."""
        sockets: list[socket.socket] = []

        def end() -> None:
            for each in sockets[-1:]:
                with contextlib.suppress(OSError):  # it may have ended by itself
                    socket.socket.shutdown(each, socket.SHUT_RDWR)

        def trace(event: str, info: dict) -> None:
            if event.endswith(("connect_tcp.complete", "start_tls.complete")):
                sockets.append(info["return_value"].get_extra_info("socket"))
                if time.monotonic() >= deadline:  # the timer fired before there was a connection to end
                    end()

        timer = threading.Timer(max(0.0, deadline - time.monotonic()), end)
        timer.daemon = True
        timer.start()
        share = max(0.0, deadline - time.monotonic()) / addresses
        connect = max(share, min(MIN_CONNECT_SECONDS, 60 / addresses))
        timeout = httpx.Timeout(self._timeout, connect=min(self._timeout, connect))
        # As stored, never compressed for the way: a size limit then counts what is really read.
        headers = {**headers, "Accept-Encoding": "identity"}
        try:
            with self._http.stream(
                method, url, headers=headers, timeout=timeout, extensions={"trace": trace}
            ) as response:
                yield response
        except httpx.HTTPError as exc:
            _in_time(deadline)
            raise RegistryError(f"Couldn't reach {urlsplit(url).hostname}: {exc}") from None
        finally:
            timer.cancel()

    def _send(
        self, method: str, url: str, *, headers: dict[str, str], limit: int, deadline: float
    ) -> tuple[httpx.Response, bytes]:
        """One request, following redirects here (each hop checked), reading at most `limit` bytes of the body, until
        `deadline`."""
        for _ in range(MAX_REDIRECTS + 1):
            addresses = _require_public(url, self._resolve)
            _in_time(deadline)
            with self._open(method, url, headers, deadline, addresses) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise RegistryError("The registry redirected without saying where.")
                    url = urljoin(url, location)
                    # A redirect goes to storage (a CDN): don't send the registry's token there.
                    headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                    continue
                body = b""
                if method != "HEAD" and response.status_code == 200:  # only the status of an error is used
                    encodings = response.headers.get("content-encoding", "").lower().split(",")
                    if {each.strip() for each in encodings} - {"", "identity"}:
                        raise RegistryError("The registry's answer is in an encoding Krater didn't ask for.")
                    for chunk in response.iter_bytes():
                        _in_time(deadline)
                        body += chunk
                        if len(body) > limit:
                            raise RegistryError("The registry's answer is too big for Krater to read.")
                _in_time(deadline)  # an answer cut off there can look finished
                return response, body
        raise RegistryError("The registry redirected too many times.")

    def _download(
        self, url: str, headers: dict[str, str], blob: Blob, path: str, deadline: float, going: Callable[[], None]
    ) -> int:
        """Stream one blob to `path`, following redirects as `_send` does. Returns the status when it isn't 200."""
        for _ in range(MAX_REDIRECTS + 1):
            addresses = _require_public(url, self._resolve)
            _in_time(deadline)
            with self._open("GET", url, headers, deadline, addresses) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise RegistryError("The registry redirected without saying where.")
                    url = urljoin(url, location)
                    headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                    continue
                if response.status_code != 200:
                    return response.status_code
                seen, size = hashlib.sha256(), 0
                with open(path, "wb") as file:
                    # Raw bytes: a layer is stored compressed, and its digest is of what is stored. No chunk size: httpx
                    # would hold bytes back until it had that many, and the checks here would wait with them.
                    for chunk in response.iter_raw():
                        _in_time(deadline)
                        going()
                        size += len(chunk)
                        if size > blob.size:
                            raise RegistryError("A layer is bigger than the image's manifest says.")
                        seen.update(chunk)
                        file.write(chunk)
                _in_time(deadline)
                if size != blob.size or f"sha256:{seen.hexdigest()}" != blob.digest:
                    raise RegistryError("A layer doesn't match its digest.")
                return 200
        raise RegistryError("The registry redirected too many times.")

    def _token(self, challenge: dict[str, str], ref: ImageRef, deadline: float) -> str:
        realm = challenge.get("realm")
        if not realm:
            raise RegistryError("The registry asked for a login Krater can't do.")
        scope = challenge.get("scope") or f"repository:{ref.repository}:pull"
        query = {"scope": scope}
        if challenge.get("service"):
            query["service"] = challenge["service"]
        url = realm + ("&" if "?" in realm else "?") + urlencode(query)
        response, body = self._send("GET", url, headers={}, limit=MAX_TOKEN_BYTES, deadline=deadline)
        if response.status_code in (401, 403):
            raise ImageUnavailable(
                f"{ref.registry} wouldn't give an anonymous token ({response.status_code}): the image may be private."
            )
        if response.status_code != 200:
            raise RegistryError(f"{ref.registry} wouldn't give an anonymous token ({response.status_code}).")
        try:
            data = json.loads(body)
            return str(data.get("token") or data["access_token"])
        except (ValueError, KeyError, TypeError):
            raise RegistryError(f"{ref.registry}'s token answer isn't one Krater can read.") from None

    def _registry_request(
        self, method: str, ref: ImageRef, path: str, *, accept: str | None, limit: int, deadline: float
    ) -> tuple[httpx.Response, bytes]:
        """A request to the registry's API, getting an anonymous token if it asks for one."""
        url = f"https://{ref.api_host}/v2/{ref.repository}/{path}"
        headers = {"Accept": accept} if accept else {}
        key = (ref.api_host, ref.repository)
        if key in self._tokens:
            headers["Authorization"] = f"Bearer {self._tokens[key]}"
        response, body = self._send(method, url, headers=headers, limit=limit, deadline=deadline)
        if response.status_code == 401:
            # No token yet, or the one kept from an earlier call has expired (the app keeps one LiveRegistry): get a
            # fresh one and ask once more. A 401 to a fresh token is the registry's answer.
            challenge = _bearer_challenge(response.headers.get("www-authenticate", ""))
            if challenge is None:
                raise ImageUnavailable(f"{ref.registry} asked for a login Krater can't do: the image may be private.")
            self._tokens[key] = self._token(challenge, ref, deadline)
            headers["Authorization"] = f"Bearer {self._tokens[key]}"
            response, body = self._send(method, url, headers=headers, limit=limit, deadline=deadline)
        if response.status_code == 404:
            raise ImageUnavailable(f"{ref.registry} has no {ref.repository}:{ref.reference}.")
        if response.status_code in (401, 403):
            raise ImageUnavailable(f"{ref.registry} refused Krater ({response.status_code}): the image may be private.")
        if response.status_code == 429:
            raise RegistryError(f"{ref.registry} is rate-limiting Krater; try again later.")
        if response.status_code != 200:  # `_send` read no body then
            raise RegistryError(f"{ref.registry} answered {response.status_code}.")
        return response, body

    # --- the two questions ----------------------------------------------------------------------------------------

    def resolve_digest(self, image: str) -> str:
        ref = parse_reference(image)
        if ref.digest:
            return ref.digest
        began = time.monotonic()
        digest = self._ask(ref, lambda deadline: self._digest(ref, deadline))
        if time.monotonic() - began < PROMPT_DIGEST_SECONDS:
            with self._lock:
                self._found = (ref.pause_key, digest)
        return digest

    def _digest(self, ref: ImageRef, deadline: float) -> str:
        accept, path = ", ".join(MANIFEST_TYPES), f"manifests/{ref.reference}"
        response, _ = self._registry_request("HEAD", ref, path, accept=accept, limit=0, deadline=deadline)
        digest = response.headers.get("docker-content-digest", "")
        if _DIGEST_RE.match(digest):
            return digest
        # Some registries don't send the header on HEAD: hash the manifest itself.
        _, body = self._registry_request("GET", ref, path, accept=accept, limit=MAX_MANIFEST_BYTES, deadline=deadline)
        return "sha256:" + hashlib.sha256(body).hexdigest()

    def _manifest(self, ref: ImageRef, reference: str, deadline: float) -> tuple[str, dict, str]:
        response, body = self._registry_request(
            "GET",
            ref,
            f"manifests/{reference}",
            accept=", ".join(MANIFEST_TYPES),
            limit=MAX_MANIFEST_BYTES,
            deadline=deadline,
        )
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        if _DIGEST_RE.match(reference) and digest != reference:
            raise RegistryError("The registry's manifest doesn't match its digest.")
        manifest = _object(body, "manifest")
        media_type = manifest.get("mediaType") or response.headers.get("content-type", "").split(";")[0]
        return digest, manifest, media_type

    def _platform_manifest(self, ref: ImageRef, deadline: float) -> tuple[str, str | None, dict]:
        """(the digest asked for, the linux/amd64 manifest's digest when that differs, that manifest)."""
        digest, manifest, media_type = self._manifest(ref, ref.reference, deadline)
        platform_digest = None
        if media_type in _INDEX_TYPES or "manifests" in manifest:
            wanted = platform_entry(manifest)
            if wanted is None:
                platforms = [_platform(each) for each in manifest.get("manifests") or [] if isinstance(each, dict)]
                found = sorted("/".join(platform) for platform in platforms if platform and platform[0] != "unknown")
                raise WrongPlatform(
                    f"This image is built only for {', '.join(found) or 'other platforms'}, and Vast's machines are "
                    "linux/amd64. Build it with docker buildx build --platform linux/amd64, then push it again."
                )
            if not _DIGEST_RE.match(str(wanted.get("digest"))):
                raise RegistryError("The registry's manifest names an image Krater can't read.")
            platform_digest, manifest, _ = self._manifest(ref, wanted["digest"], deadline)
        return digest, platform_digest, manifest

    def pull_manifests(self, image: str) -> PulledImage:
        ref = parse_reference(image)
        if not ref.digest:
            raise RegistryError("Only an image pinned by digest can be copied.")
        manifests = [self._pulled_manifest(ref, ref.digest)]
        _, platform_digest, _ = self._platform_manifest(ref, time.monotonic() + ANSWER_SECONDS)
        if platform_digest is not None:
            index = json.loads(manifests[0].body)
            # Docker 29 also reads the build's attestations (provenance, SBOM) of the platform it pulls, and fails the
            # pull when it can't: they are entries that name that platform's manifest.
            attestations = [
                each.get("digest")
                for each in index.get("manifests", [])
                if isinstance(each, dict)
                and (each.get("annotations") or {}).get("vnd.docker.reference.digest") == platform_digest
            ]
            if len(attestations) > MAX_ATTESTATIONS:  # Docker would ask for the ones left out, and fail
                raise RegistryError(f"The image has more than {MAX_ATTESTATIONS} attestations.")
            for digest in [platform_digest, *attestations]:
                if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
                    raise RegistryError("The image's index names a manifest Krater can't read.")
                manifests.append(self._pulled_manifest(ref, digest))
        blobs: dict[str, Blob] = {}
        for manifest in manifests[1:] or manifests:
            blobs |= _blobs(json.loads(manifest.body))
        return PulledImage(manifests, list(blobs.values()))

    def _pulled_manifest(self, ref: ImageRef, digest: str) -> PulledManifest:
        response, body = self._registry_request(
            "GET",
            ref,
            f"manifests/{digest}",
            accept=", ".join(MANIFEST_TYPES),
            limit=MAX_MANIFEST_BYTES,
            deadline=time.monotonic() + ANSWER_SECONDS,
        )
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise RegistryError("The registry's manifest doesn't match its digest.")
        try:
            media_type = json.loads(body).get("mediaType") or response.headers.get("content-type", "").split(";")[0]
        except (ValueError, AttributeError):
            raise RegistryError("The registry's manifest isn't JSON.") from None
        if media_type not in MANIFEST_TYPES:
            raise RegistryError("The image's manifest is of a kind Krater can't copy.")
        return PulledManifest(digest, media_type, body)

    def download_blob(
        self, image: str, blob: Blob, path: str, *, deadline: float, going: Callable[[], None] = lambda: None
    ) -> None:
        ref = parse_reference(image)
        key, url = (ref.api_host, ref.repository), f"https://{ref.api_host}/v2/{ref.repository}/blobs/{blob.digest}"
        status = None
        for retry in (False, True):
            if retry:  # no token yet, or it ran out during a long copy: this small request gets a fresh one
                self._tokens.pop(key, None)
                self._registry_request(
                    "HEAD",
                    ref,
                    f"manifests/{ref.reference}",
                    accept=", ".join(MANIFEST_TYPES),
                    limit=0,
                    deadline=time.monotonic() + ANSWER_SECONDS,
                )
            headers = {}
            if key in self._tokens:
                headers["Authorization"] = f"Bearer {self._tokens[key]}"
            status = self._download(url, headers, blob, path, deadline, going)
            if status == 200:
                return
            if status != 401:
                break
        raise RegistryError(f"{ref.registry} answered {status} for a layer.")

    def image_size(self, image: str) -> int:
        """The linux/amd64 image's compressed size in bytes: the sum of its layers, from the manifest only."""
        ref = parse_reference(image)
        return self._ask(ref, lambda deadline: _layers_size(self._platform_manifest(ref, deadline)[2]))

    def inspect(self, image: str) -> ImageDetails:
        ref = parse_reference(image)
        return self._ask(ref, lambda deadline: self._inspect(ref, deadline))

    def _inspect(self, ref: ImageRef, deadline: float) -> ImageDetails:
        digest, platform_digest, manifest = self._platform_manifest(ref, deadline)
        config_digest = (manifest.get("config") or {}).get("digest", "")
        if not _DIGEST_RE.match(config_digest):
            raise RegistryError("The image's manifest names no config Krater can read.")
        _, body = self._registry_request(
            "GET", ref, f"blobs/{config_digest}", accept=None, limit=MAX_CONFIG_BYTES, deadline=deadline
        )
        if "sha256:" + hashlib.sha256(body).hexdigest() != config_digest:
            raise RegistryError("The image's config doesn't match its digest.")
        return _details(digest, platform_digest, manifest, _object(body, "image config"))


def _object(body: bytes, what: str) -> dict:
    try:
        value = json.loads(body)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise RegistryError(f"The registry's {what} isn't a JSON object.")
    return value


def platform_entry(index: dict) -> dict | None:
    """The entry of an image index that Krater's machines run: the first linux/amd64 one."""
    entries = [each for each in index.get("manifests") or [] if isinstance(each, dict)]
    return next((each for each in entries if _platform(each) == PLATFORM), None)


def _platform(entry: dict) -> tuple[str, str] | None:
    """An index entry's (os, architecture), or `None` when it doesn't give them as plain names."""
    platform = entry.get("platform")
    names = (platform.get("os"), platform.get("architecture")) if isinstance(platform, dict) else (None, None)
    return names if all(isinstance(each, str) and _TAG_RE.match(each) for each in names) else None


def _blobs(manifest: dict) -> dict[str, Blob]:
    """A manifest's config and layers, by digest."""
    blobs = {}
    for item in [manifest.get("config"), *(manifest.get("layers") or [])]:
        digest, size = (item or {}).get("digest"), (item or {}).get("size")
        if not isinstance(digest, str) or not _DIGEST_RE.match(digest) or type(size) is not int or size < 0:
            raise RegistryError("The image's manifest names a layer Krater can't read.")
        if item.get("urls"):
            raise RegistryError("The image has a layer that its registry doesn't hold.")
        blobs[digest] = Blob(digest, size)
    if len(blobs) > MAX_BLOBS:
        raise RegistryError(f"The image has more than {MAX_BLOBS - 1} layers.")
    return blobs


def _layers_size(manifest: dict) -> int:
    layers = manifest.get("layers") or []
    sizes = [layer.get("size") if isinstance(layer, dict) else None for layer in layers]
    if any(type(size) is not int or size < 0 for size in sizes) or sum(sizes) > MAX_IMAGE_BYTES:
        raise RegistryError("The registry's manifest has layer sizes Krater can't read.")
    return sum(sizes)


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _strings(value) -> list[str]:
    return [str(each) for each in value] if isinstance(value, list) else []


def _details(digest: str, platform_digest: str | None, manifest: dict, config: dict) -> ImageDetails:
    run = config.get("config") or {}
    if not isinstance(run, dict):
        raise RegistryError("The image's config isn't one Krater can read.")
    layers = manifest.get("layers") or []
    labels = run.get("Labels") or {}
    return ImageDetails(
        digest=digest,
        platform_digest=platform_digest,
        platform=f"{config.get('os', '?')}/{config.get('architecture', '?')}",
        created=_text(config.get("created")),
        size_bytes=_layers_size(manifest),
        layers=len(layers),
        entrypoint=_strings(run.get("Entrypoint")),
        cmd=_strings(run.get("Cmd")),
        user=_text(run.get("User")),
        working_dir=_text(run.get("WorkingDir")),
        env=_strings(run.get("Env")),
        labels={str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {},
        exposed_ports=sorted(str(port) for port in (run.get("ExposedPorts") or {})),
        history=[
            HistoryStep(
                created=_text(step.get("created")),
                created_by=str(step.get("created_by") or ""),
                empty_layer=bool(step.get("empty_layer")),
            )
            for step in config.get("history") or []
            if isinstance(step, dict)
        ],
    )


class FakeRegistry:
    """An in-memory registry for tests: `add` an image reference with its details; `fail` makes every call fail;
    an image in `missing` is one the registry refuses (`ImageUnavailable`). Any other unknown image fails as a
    registry that couldn't say."""

    def __init__(self) -> None:
        self.digests: dict[str, str] = {}
        self.details: dict[str, ImageDetails] = {}
        self.fail: str | None = None
        self.missing: set[str] = set()
        #: Registry hosts `check_host` refuses.
        self.unsafe: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        #: What `pull_manifests` answers, by pinned image, and each blob's bytes by digest.
        self.images: dict[str, PulledImage] = {}
        self.blobs: dict[str, bytes] = {}

    def pull_manifests(self, image: str) -> PulledImage:
        if self.fail:
            raise RegistryError(self.fail)
        if image not in self.images:
            raise RegistryError(f"No such image: {image}.")
        return self.images[image]

    def download_blob(
        self, image: str, blob: Blob, path: str, *, deadline: float, going: Callable[[], None] = lambda: None
    ) -> None:
        going()
        self.calls.append(("blob", blob.digest))
        with open(path, "wb") as file:
            file.write(self.blobs[blob.digest])

    def check_host(self, image: str) -> None:
        host = parse_reference(image).registry
        if host in self.unsafe:
            raise UnsafeHostError(f"{host} isn't a public address, so Krater won't connect to it.")

    def add(self, image: str, details: ImageDetails) -> None:
        self.digests[image] = details.digest
        self.details[image] = details
        self.details[parse_reference(image).pinned(details.digest)] = details

    def resolve_digest(self, image: str) -> str:
        self.calls.append(("resolve", image))
        if self.fail:
            raise RegistryError(self.fail)
        ref = parse_reference(image)
        if image in self.missing:
            raise ImageUnavailable(f"{ref.registry} has no {ref.repository}:{ref.reference}.")
        if ref.digest:
            return ref.digest
        if image not in self.digests:
            raise RegistryError(f"{ref.registry} has no {ref.repository}:{ref.reference}.")
        return self.digests[image]

    def inspect(self, image: str) -> ImageDetails:
        self.calls.append(("inspect", image))
        if self.fail:
            raise RegistryError(self.fail)
        if image not in self.details:
            raise RegistryError(f"No such image: {image}.")
        return self.details[image]

    def image_size(self, image: str) -> int:
        self.calls.append(("size", image))
        if self.fail:
            raise RegistryError(self.fail)
        if image not in self.details:
            raise RegistryError(f"No such image: {image}.")
        return self.details[image].size_bytes


_live: LiveRegistry | None = None
_scheduler: LiveRegistry | None = None


def get_registry() -> Registry:
    """The registry client the portal uses, and image imports where no egress proxy is set (a FastAPI dependency; tests
    override it). It always checks a host's addresses itself: only an import leaves that to the egress proxy."""
    global _live
    if _live is None:
        _live = LiveRegistry()
    return _live


def scheduler_registry() -> Registry:
    """The registry client the scheduler uses, which leaves a slow registry alone for a while."""
    global _scheduler
    if _scheduler is None:
        _scheduler = LiveRegistry(pauses=True)
    return _scheduler


@functools.cache
def registry_behind_proxy(proxy: str) -> Registry:
    """For an import whose worker has just proved that it is behind the egress proxy (`krater.compute.egress_guard`):
    it can't look names up, and the proxy checks the address it connects to."""
    return LiveRegistry(resolve=None, proxy=proxy)


__all__ = [
    "DOCKER_HUB",
    "FakeRegistry",
    "HistoryStep",
    "ImageDetails",
    "ImageRef",
    "ImageUnavailable",
    "LiveRegistry",
    "Registry",
    "RegistryError",
    "RegistryPaused",
    "UnsafeHostError",
    "get_registry",
    "is_public",
    "registry_behind_proxy",
    "parse_reference",
    "scheduler_registry",
]
