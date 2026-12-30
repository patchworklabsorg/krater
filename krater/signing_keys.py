"""The public keys of Patchwork's image signatures (docs/compute/images.md "Signing"), as the settings and the partner
machines name them. Public keys only: the private one is read by `krater.compute.image_signing` alone."""

from __future__ import annotations

import base64
import binascii
import hashlib
from functools import lru_cache

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

#: How many keys Krater and a machine's agent (runner/imageverify.go) take.
MAX_KEYS = 16


def text_of(key: Ed25519PublicKey) -> str:
    """A key on one line: what stands between the first and the last line of its PEM file."""
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(der).decode()


def parse(text: str) -> Ed25519PublicKey:
    """Raises `ValueError` for anything but one Ed25519 public key as `text_of` writes it."""
    refused = ValueError(
        "it isn't an Ed25519 public key on one line (python -m krater.compute.image_signing public KEYFILE prints it)"
    )
    try:
        key = serialization.load_der_public_key(base64.b64decode(text, validate=True))
    except (ValueError, binascii.Error):
        raise refused from None
    if not isinstance(key, Ed25519PublicKey) or text_of(key) != text:
        raise refused
    return key


@lru_cache(maxsize=64)
def key_id(text: str) -> str:
    """A key's name: the sha256 of its DER form, in hex."""
    return hashlib.sha256(base64.b64decode(text)).hexdigest()


def pem(text: str) -> str:
    """The key as the file that `apptainer verify --key` reads."""
    return f"-----BEGIN PUBLIC KEY-----\n{text}\n-----END PUBLIC KEY-----\n"
