"""Private keys made at run time, for tests of what Krater refuses: no key block is ever written in the repo."""

from __future__ import annotations

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

_FORMATS = {
    "openssh": serialization.PrivateFormat.OpenSSH,
    "pkcs8": serialization.PrivateFormat.PKCS8,
    "traditional": serialization.PrivateFormat.TraditionalOpenSSL,
}


def private_key(kind: str = "ed25519", form: str = "openssh", *, password: bytes | None = None) -> str:
    key = {
        "ed25519": ed25519.Ed25519PrivateKey.generate,
        "ec": lambda: ec.generate_private_key(ec.SECP256R1()),
        "rsa": lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048),
    }[kind]()
    encryption = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    return key.private_bytes(serialization.Encoding.PEM, _FORMATS[form], encryption).decode()


def body_line(key: str) -> str:
    """A line of `key`'s contents: what a message or a page must never repeat."""
    return key.splitlines()[1]
