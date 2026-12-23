"""Signing the SIFs that Krater stores (docs/compute/images.md "Signing"), with `KRATER_COMPUTE_IMAGE_SIGNING_KEYS` set.

A signature says that Krater built the file, or scanned what the team made, in the same run: it is never given to a file
because the database says so. The machine that runs the SIF checks it against the keys in its own configuration
(runner/imageverify.go), so whoever can write to the storage and to the database still can't have a machine run a file
that Krater never built or scanned.

The private key is an Ed25519 key in a PEM file, `KRATER_COMPUTE_IMAGE_SIGNING_KEY_FILE`, that only the import worker
has. `apptainer` gets its path, never the key itself, and nothing here logs what a tool says. The first public key in
the settings is that of the private one. The others are older ones, whose SIFs still count as signed.

    python -m krater.compute.image_signing new KEYFILE      make a key, and print its public part
    python -m krater.compute.image_signing public KEYFILE   print the public part of one
"""

from __future__ import annotations

import os
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from krater import signing_keys
from krater.compute.image_import import ApptainerBuilder, DiskShort, ImportFailed, NotReady
from krater.compute.image_room import NoRoom
from krater.compute.image_scanner import ScanFailed, sif_layout
from krater.config import Settings
from krater.models import DefinitionBuild, ImageCopy, ImageImport, SifUpload

#: A SIF that a member signed has one or two signatures. Each is removed by a program of its own.
MAX_OLD_SIGNATURES = 32
#: The longest that one step may take: it reads up to 30 GB from the disk.
TOOL_TIMEOUT_SECONDS = 60 * 60


class SignFailed(ImportFailed):
    """The message is Krater's own, with nothing of what a tool said."""


def accepted(settings: Settings) -> frozenset[str]:
    """The ids of the keys whose signatures count. Empty: signing is off."""
    return frozenset(signing_keys.key_id(each) for each in settings.compute_image_signing_keys)


def missing(image: ImageCopy | ImageImport | DefinitionBuild | SifUpload, settings: Settings) -> bool:
    """Whether `image` is a SIF that needs a signature before a job may run it. A private copy is no SIF."""
    keys = accepted(settings)
    return bool(keys) and not isinstance(image, ImageCopy) and image.signed_by not in keys


class Signer(Protocol):
    #: The id of the key that it signs with.
    key_id: str

    def sign(self, path: str) -> None:
        """Sign the SIF at `path` in place. What others signed it with is removed."""
        ...


@dataclass
class ApptainerSigner:
    tool: ApptainerBuilder
    key_file: str
    #: The public key, on one line.
    public: str
    key_id: str = field(init=False)

    def __post_init__(self) -> None:
        self.key_id = signing_keys.key_id(self.public)

    def sign(self, path: str) -> None:
        try:
            with open(path, "rb") as file:
                layout = sif_layout(file, os.path.getsize(path))
        except ScanFailed as exc:
            raise SignFailed(str(exc)) from None
        if len(layout.signatures) > MAX_OLD_SIGNATURES:
            raise SignFailed(f"The SIF has more than {MAX_OLD_SIGNATURES} signatures already.")
        # `apptainer verify` wants every signature of a SIF to be from the one key it is given, so another's must go.
        for number in layout.signatures:
            self._run(["apptainer", "sif", "del", str(number), path], "Removing an old signature")
        self._run(["apptainer", "sign", "--key", self.key_file, path], "Signing the SIF")
        with tempfile.NamedTemporaryFile("w", suffix=".pem") as public:
            public.write(signing_keys.pem(self.public))
            public.flush()
            # What a machine will do. A SIF with a part that no signature covers fails here, and never leaves.
            self._run(["apptainer", "verify", "--key", public.name, path], "Checking the new signature")

    def _run(self, command: list[str], name: str) -> None:
        with tempfile.TemporaryDirectory(prefix="krater-apptainer-", dir=self.tool.work_dir) as home:
            env = {key: value for key, value in self.tool.env(home).items() if "PROXY" not in key.upper()}
            try:
                self.tool.run(command, env, hidden_as=name)
            except DiskShort as exc:
                raise NoRoom(str(exc)) from None
            except ImportFailed as exc:
                raise SignFailed(str(exc)) from None


def signer_for(settings: Settings, tool: ApptainerBuilder) -> Signer | None:
    """The import worker's signer, or `None` with signing off. Raises `NotReady` when it has no key, or not the one that
    goes with the settings: machines would refuse what it signs."""
    if not settings.compute_image_signing_keys:
        return None
    path = settings.compute_image_signing_key_file
    if not path:
        raise NotReady("Image signing is on, and this worker has no KRATER_COMPUTE_IMAGE_SIGNING_KEY_FILE.")
    public = public_of(path)
    if public != settings.compute_image_signing_keys[0]:
        raise NotReady(
            "The image signing key of this worker isn't the first one in KRATER_COMPUTE_IMAGE_SIGNING_KEYS "
            f"(it is {signing_keys.key_id(public)[:12]})."
        )
    tool = ApptainerBuilder(**{**vars(tool), "timeout": min(tool.timeout, TOOL_TIMEOUT_SECONDS)})
    return ApptainerSigner(tool, path, public)


def public_of(path: str) -> str:
    """The public part of the private key in the file at `path`. Raises `NotReady`, which quotes nothing of the file."""
    try:
        with open(path, "rb") as file:
            key = serialization.load_pem_private_key(file.read(1 << 16), password=None)
    except OSError as exc:
        raise NotReady(f"The image signing key's file can't be read ({type(exc).__name__}).") from None
    except (ValueError, TypeError):  # TypeError: it has a password
        key = None
    if not isinstance(key, Ed25519PrivateKey):
        raise NotReady("The image signing key's file doesn't hold one Ed25519 private key in PEM, without a password.")
    return signing_keys.text_of(key.public_key())


@dataclass
class FakeSigner:
    """For tests: appends its key's id to the file. `fail` makes it refuse."""

    key_id: str
    fail: Exception | None = None
    signed: list[bytes] = field(default_factory=list)

    def sign(self, path: str) -> None:
        if self.fail:
            raise self.fail
        with open(path, "ab+") as file:
            file.seek(0)
            self.signed.append(file.read())
            file.write(b"|signed by " + self.key_id.encode())


def new_key(path: str) -> str:
    """Make a private key in a new file that only its owner can read. Returns the public part."""
    key = Ed25519PrivateKey.generate()
    body = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(body)
    return signing_keys.text_of(key.public_key())


def main(arguments: list[str]) -> int:
    if len(arguments) != 2 or arguments[0] not in ("new", "public"):
        print("usage: python -m krater.compute.image_signing new|public KEYFILE", file=sys.stderr)
        return 2
    try:
        public = (new_key if arguments[0] == "new" else public_of)(arguments[1])
    except (NotReady, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"public key  {public}\nkey id      {signing_keys.key_id(public)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
