"""The public keys of image signatures (`krater.signing_keys`) and their settings."""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from pydantic import ValidationError

from krater import signing_keys
from krater.config import Settings

#: The same key and name as in runner/imageverify_test.go: a machine and Krater must name a key alike.
KEY = "MCowBQYDK2VwAyEA11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo="
KEY_ID = "06e3fd8fda29bb60ab59557de61edb0aecdb231134be30e75b455f8e1b792fa9"


def make_key() -> str:
    return signing_keys.text_of(ed25519.Ed25519PrivateKey.generate().public_key())


def test_a_key_has_a_name_and_a_file() -> None:
    assert signing_keys.key_id(KEY) == KEY_ID
    read = serialization.load_pem_public_key(signing_keys.pem(KEY).encode())
    assert signing_keys.text_of(read) == KEY == signing_keys.text_of(signing_keys.parse(KEY))


def _curve() -> str:
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(der).decode()


@pytest.mark.parametrize(
    "text", ["", "nonsense", "bm90IGEga2V5", signing_keys.pem(KEY), KEY + "\n", KEY[:-4], _curve()]
)
def test_anything_else_is_no_key(text) -> None:
    with pytest.raises(ValueError, match="Ed25519 public key on one line"):
        signing_keys.parse(text)


def test_the_settings_take_public_keys_and_never_repeat_a_wrong_value(monkeypatch) -> None:
    other = make_key()
    on = {"compute_pin_image_digest": True, "compute_image_imports": True, "compute_image_scans": True}
    monkeypatch.setenv("KRATER_COMPUTE_IMAGE_SIGNING_KEYS", f"{KEY}, {other}")
    assert Settings(**on).compute_image_signing_keys == [KEY, other]
    with pytest.raises(ValidationError, match="KRATER_COMPUTE_IMAGE_SCANS"):
        Settings(**{**on, "compute_image_scans": False})
    monkeypatch.setenv("KRATER_COMPUTE_IMAGE_SIGNING_KEYS", "")
    assert Settings().compute_image_signing_keys == []

    # Somebody puts the private key there.
    private = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    secret = base64.b64encode(private).decode()
    for wrong in (secret, f"{KEY},{KEY}", ",".join(make_key() for _ in range(signing_keys.MAX_KEYS + 1))):
        monkeypatch.setenv("KRATER_COMPUTE_IMAGE_SIGNING_KEYS", wrong)
        with pytest.raises(ValidationError) as refused:
            Settings(**on)
        assert "KRATER_COMPUTE_IMAGE_SIGNING_KEYS" in str(refused.value) and secret not in str(refused.value)
