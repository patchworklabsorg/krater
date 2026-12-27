"""`krater.hub`: the only place that talks to Hugging Face. It reads public models, without an account.

Members name a model, never an address: every request goes to `HUB` or to where it redirects over HTTPS.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

import httpx

HUB = "https://huggingface.co"
_SECONDS = httpx.Timeout(20.0, connect=10.0)
#: A download with no byte for this long is broken.
_STALL_SECONDS = httpx.Timeout(60.0, connect=15.0)
_SHA256 = re.compile(r"[0-9a-f]{64}")


class HubError(Exception):
    """Hugging Face didn't answer, or said something else than expected. Trying again can help."""


class NoSuchModel(Exception):
    """There is no public model with that name or version."""


class NeedsLicense(Exception):
    """People must accept something on Hugging Face first."""


@dataclass(frozen=True)
class HubFile:
    name: str
    size: int
    sha256: str | None = None  # it says so for large files only


@dataclass(frozen=True)
class HubModel:
    repo: str
    revision: str  # the commit, whatever name it was asked by
    files: tuple[HubFile, ...]
    license: str | None = None


class Hub(Protocol):
    def describe(self, repo: str, revision: str = "main") -> HubModel: ...

    def read(self, repo: str, revision: str, name: str, start: int = 0) -> Any:
        """A context manager: the file's bytes from `start` on, in chunks."""
        ...


def _only_https(request: httpx.Request) -> None:
    """Also for each address that an answer redirects to."""
    if request.url.scheme != "https":
        raise HubError("Hugging Face sent Krater to an address without HTTPS.")


class LiveHub:
    def __init__(self, *, proxy: str | None = None, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(
            proxy=proxy,
            transport=transport,
            timeout=_SECONDS,
            headers={"User-Agent": "python-httpx"},
            event_hooks={"request": [_only_https]},
        )

    def describe(self, repo: str, revision: str = "main") -> HubModel:
        address = f"{HUB}/api/models/{quote(repo)}/revision/{quote(revision, safe='')}"
        try:
            answer = self._http.get(address, params={"blobs": "true"}, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise HubError(f"Hugging Face didn't answer ({type(exc).__name__}).") from exc
        if answer.status_code in (401, 403, 404):  # 401 also for a name that nobody has
            raise NoSuchModel(repo)
        if answer.status_code != 200:
            raise HubError(f"Hugging Face answered {answer.status_code}.")
        try:
            said = answer.json()
            if said.get("gated"):
                raise NeedsLicense(repo)
            if said.get("private") or said.get("disabled"):
                raise NoSuchModel(repo)
            files = []
            for each in said["siblings"]:
                sha256 = (each.get("lfs") or {}).get("sha256")
                checked = sha256 if isinstance(sha256, str) and _SHA256.fullmatch(sha256) else None
                files.append(HubFile(str(each["rfilename"]), int(each["size"]), checked))
            license_ = (said.get("cardData") or {}).get("license")
            return HubModel(
                repo=str(said.get("id") or repo),
                revision=str(said["sha"]),
                files=tuple(files),
                license=license_[:100] if isinstance(license_, str) else None,
            )
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HubError("Hugging Face answered something that Krater can't read.") from exc

    @contextmanager
    def read(
        self, repo: str, revision: str, name: str, start: int = 0, end: int | None = None
    ) -> Iterator[Iterator[bytes]]:
        address = f"{HUB}/{quote(repo)}/resolve/{quote(revision, safe='')}/{quote(name)}"
        headers = {"Accept-Encoding": "identity"}
        if start or end is not None:
            headers["Range"] = f"bytes={start}-{'' if end is None else end - 1}"
        try:
            with self._http.stream(
                "GET", address, headers=headers, follow_redirects=True, timeout=_STALL_SECONDS
            ) as answer:
                if answer.status_code in (401, 403, 404):
                    raise NoSuchModel(repo)
                if answer.status_code != (206 if "Range" in headers else 200):
                    raise HubError(f"Hugging Face answered {answer.status_code}.")
                # As it comes: gathered into chunks of a size, a slow one would show nothing, and couldn't be ended.
                yield answer.iter_raw()
        except httpx.HTTPError as exc:
            raise HubError(f"The download from Hugging Face broke off ({type(exc).__name__}).") from exc


class FakeHub:
    """For tests: models by name, as `{file: content}`. `gated` ones need a licence; `down` answers nothing."""

    def __init__(self, models: dict[str, dict[str, bytes]] | None = None):
        self.models = models or {}
        self.gated: set[str] = set()
        self.down = False
        self.reads: list[tuple[str, int]] = []
        self.break_after: int | None = None  # the next read of a longer file ends after this many bytes

    def describe(self, repo: str, revision: str = "main") -> HubModel:
        import hashlib

        if self.down:
            raise HubError("Hugging Face didn't answer (ConnectError).")
        if repo in self.gated:
            raise NeedsLicense(repo)
        if repo not in self.models:
            raise NoSuchModel(repo)
        files = tuple(
            HubFile(name, len(content), hashlib.sha256(content).hexdigest() if len(content) > 1000 else None)
            for name, content in self.models[repo].items()
        )
        return HubModel(repo=repo, revision="c" * 40, files=files, license="mit")

    @contextmanager
    def read(
        self, repo: str, revision: str, name: str, start: int = 0, end: int | None = None
    ) -> Iterator[Iterator[bytes]]:
        self.reads.append((name, start))
        if self.down:
            raise HubError("Hugging Face didn't answer (ConnectError).")
        content, cut = self.models[repo][name][start:end], self.break_after
        if cut is not None and cut < len(content):
            self.break_after = None
        else:
            cut = None

        def chunks() -> Iterator[bytes]:
            whole = content if cut is None else content[:cut]
            for at in range(0, len(whole), 1000):
                yield whole[at : at + 1000]
            if cut is not None:
                raise HubError("The download from Hugging Face broke off (ReadError).")

        yield chunks()


@functools.cache
def _live(proxy: str | None) -> LiveHub:
    return LiveHub(proxy=proxy)


def get_hub(proxy: str | None = None) -> Hub:
    return _live(proxy or None)


__all__ = ["FakeHub", "Hub", "HubError", "HubFile", "HubModel", "LiveHub", "NeedsLicense", "NoSuchModel", "get_hub"]
