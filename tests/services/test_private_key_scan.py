"""The scan for private keys (`krater.services.private_keys.contains`): what it finds, what it leaves alone, and that
its time and memory stay small whatever it's given. The CLI's copy is run on all of it too."""

from __future__ import annotations

import base64
import functools
import importlib.util
import inspect
import json
import time
import tracemalloc
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from krater.services import private_keys
from tests.keys import private_key


def _cli():
    path = Path(__file__).resolve().parents[2] / "cli" / "src" / "krater_cli" / "private_keys.py"
    spec = importlib.util.spec_from_file_location("cli_private_keys", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLI = _cli()


def _found(text: str | None) -> bool:
    found = private_keys.contains(text)
    assert CLI.contains(text) is found
    return found


def test_the_cli_has_the_same_scan() -> None:
    def scan(module) -> str:
        source = inspect.getsource(module)
        return source[source.index("# -- The scan") : source.index("# -- End of the scan")]

    assert scan(CLI) == scan(private_keys)


# -- What is found ---------------------------------------------------------------------------------------------------


def _shapes(key: str) -> dict[str, str]:
    """The ways a key ends up in a text."""
    lines = key.splitlines()
    return {
        "as it is": key,
        "in a fence": f"My setup:\n\n```\n{key}```\nThanks!",
        "CRLF": key.replace("\n", "\r\n"),
        "quoted": "\n".join(f"> {line}" for line in lines),
        "indented": "\n".join(f"    {line}" for line in lines),
        "in a command": f"echo '{key}' > key && python train.py",
        "literal \\n": key.replace("\n", "\\n"),
        "literal \\r\\n": key.replace("\n", "\\r\\n"),
        "JSON in JSON": json.dumps(json.dumps({"key": key})),
        "one line": " ".join(lines),
        "one line, then text": " ".join(lines) + "\nThanks!",
        "a string per line": "\n".join(f'"{line}\\n"' for line in lines),
        "joined with +": " +\n  ".join(f'"{line}\\n"' for line in lines),
        "joined with + on one line": "+".join(f"'{line}\\n'" for line in lines),
        "joined with + first": "\n  + ".join(f'"{line}\\n"' for line in lines),
        "a list": "[\n" + ",\n".join(f"    '{line}'" for line in lines) + "\n]",
        "a JSON array": json.dumps(lines),
        "shell lines": " \\\n".join(lines),
        "added in a diff": "\n".join(f"+{line}" for line in lines),
        "removed in a diff": "\n".join(f"-{line}" for line in lines),
        "strings removed in a diff": "\n".join(f'-    "{line}\\n"' for line in lines),
    }


def _pgp(comments: int = 0) -> str:
    notes = "".join(f"Comment: line {n} of a long note, C:\\keys and https://example.com\n" for n in range(comments))
    body = base64.b64encode(bytes(range(48))).decode()
    return (
        f"-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n{notes}\n{body}\n{body}\n=abcd\n"
        "-----END PGP PRIVATE KEY BLOCK-----\n"
    )


def _putty(kind: str = "ssh-ed25519", encryption: str = "none") -> str:
    return (
        f"PuTTY-User-Key-File-3: {kind}\nEncryption: {encryption}\nComment: laptop\nPublic-Lines: 1\n{'B' * 64}\n"
        f"Private-Lines: 1\n{'A' * 64}\nPrivate-MAC: {'0a' * 32}\n"
    )


KEYS = {
    "ed25519": lambda: private_key(),
    "ed25519 pkcs8": lambda: private_key(form="pkcs8"),
    "ed25519 pkcs8 encrypted": lambda: private_key(form="pkcs8", password=b"hunter22"),
    "ec": lambda: private_key("ec", "traditional"),
    "ec encrypted": lambda: private_key("ec", "traditional", password=b"hunter22"),
    "rsa": lambda: private_key("rsa"),
    "rsa pkcs8": lambda: private_key("rsa", "pkcs8"),
    "rsa traditional": lambda: private_key("rsa", "traditional"),
    "rsa encrypted": lambda: private_key("rsa", "traditional", password=b"hunter22"),  # Proc-Type and DEK-Info
    "pgp": _pgp,
    "pgp with a comment": lambda: _pgp(1),
    "pgp with a long note": lambda: _pgp(40),
    "putty": _putty,
    "putty encrypted": lambda: _putty("rsa2", "aes256-cbc"),
    "putty certificate": lambda: _putty("ssh-ed25519-cert-v01@openssh.com"),
}


@functools.cache
def _one(kind: str) -> str:
    """The same key for each shape: a new RSA key takes a while."""
    return KEYS[kind]()


@pytest.mark.parametrize("shape", _shapes(""))
@pytest.mark.parametrize("kind", KEYS)
def test_a_key_is_found_in_every_shape(kind, shape) -> None:
    assert _found(_shapes(_one(kind))[shape])


def test_a_key_after_a_header_that_is_only_named_is_found() -> None:
    assert _found(f"I pasted `{HEADER}` and so on:\n{private_key(form='pkcs8')}")


def test_an_openssh_key_is_found_without_its_first_line_or_with_a_passphrase() -> None:
    assert _found("\n".join(private_key().splitlines()[1:]))
    # `cryptography` needs bcrypt to write one with a passphrase, so this is only its shape: it names its cipher.
    blob = b"openssh-key-v1\0" + b"\0\0\0\naes256-ctr" + b"\0\0\0\x06bcrypt" + bytes(range(200))
    body = base64.encodebytes(blob).decode()
    assert _found(f"-----BEGIN OPENSSH PRIVATE KEY-----\n{body}")
    assert _found(body)


# -- What is left alone ----------------------------------------------------------------------------------------------

HEADER = "-----BEGIN PRIVATE KEY-----"
SHA = "bf8738c215fbe0e52e23e11bb463a16a8c2b7c8b"
LONG_NAME = "PrivateKeyBlockScannerConfigurationFactoryBeanDefinitionReader"


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "We never store a private key.",
        f"Our scanner looks for `{HEADER}` in a repository.",
        "-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----",
        f"We look for `{HEADER}` in a repository, see https://example.com/patchwork/tools/scanner/rules/private/keys",
        f"We look for `{HEADER}` (scanner/rules/private/keys/openssh/and/pkcs8/and/all/the/others/too).",
        f"We look for {HEADER} since {SHA}",
        f"{HEADER} {SHA}",
        f"{HEADER}\n{SHA}\n",
        f"{HEADER}\n{SHA}{SHA[:24]}\n",  # a SHA-256
        f"The marker is '{HEADER}': {LONG_NAME} finds it.",
        f"{HEADER}\n\nThen {LONG_NAME} reads it.",
        f"{HEADER}\nNote: {LONG_NAME} reads it.\n",
        f"{HEADER}\n-----END PRIVATE KEY-----\n{LONG_NAME}",
        f"-----BEGIN PGP PRIVATE KEY BLOCK----- Comment: removed -----END PGP PRIVATE KEY BLOCK----- {LONG_NAME}",
        f"MARKERS = ['{HEADER}', '-----BEGIN RSA PRIVATE KEY-----', {LONG_NAME}]",
        "A file that starts with PuTTY-User-Key-File-3: is a PuTTY key. Encryption: we don't support it.",
    ],
)
def test_text_that_isnt_a_key(text) -> None:
    assert not _found(text)


def test_public_keys_and_certificates() -> None:
    public = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    pem = public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    ssh = public.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    for text in (pem, ssh, pem.replace("PUBLIC KEY", "CERTIFICATE")):
        for shape, given in _shapes(text).items():
            assert not _found(given), shape


# -- Time and memory -------------------------------------------------------------------------------------------------

FILLED = f"{HEADER}\n" + "Comment: a\n" * 740  # about the most one first line can make the scan read
STARTS = (
    "",
    f"{HEADER}\n",
    f"{HEADER}\nComment: ",
    "-----BEGIN PGP PRIVATE KEY BLOCK----- Comment: ",
    "PuTTY-User-Key-File-3: a",
)
UNITS = (
    f"{HEADER}\n",
    f"{HEADER} ",
    f"{HEADER}\\n",
    f"{HEADER}\nComment: a\n",
    f"Comment: {HEADER}\n",
    FILLED,
    f"{HEADER}\n" + "\n" * 8_200,
    f"{HEADER}\n" + "\\" * 8_200,
    f"{HEADER}\n" + "+ " * 4_100,
    f"{HEADER}\nComment: " + "\\ " * 4_100,
    f"{HEADER}\nComment: " + "a" * 8_200,
    "Proc-Type: 4,ENCRYPTED ",
    "DEK-Info: A," + "A" * 40 + "Comment: ",
    "PuTTY-User-Key-File-3: ssh-ed25519\n",
    "PuTTY-User-Key-File-3: ",
    "-----BEGIN ",
    "-----BEGIN A A A A ",
    "-",
    "+",
    ",",
    '"',
    "\\",
    "\\n",
    " ",
    "\n",
    "\n-",
    "A",
    "a-",
    "a: ",
)


@pytest.mark.parametrize("unit", UNITS, ids=[repr(u[:40]) + f"x{len(u)}" for u in UNITS])
@pytest.mark.timed
def test_time_and_memory_dont_depend_on_what_repeats(unit) -> None:
    for start in STARTS:
        text = start + unit * (1_000_000 // len(unit))
        started = time.process_time()
        private_keys.contains(text)
        assert time.process_time() - started < 0.5
        tracemalloc.start()
        private_keys.contains(text)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert peak < 1_000_000


@pytest.mark.parametrize(
    "unit", ["\n", " ", "Comment: a\n", f"{HEADER}\n", FILLED, "A"], ids=["n", "s", "c", "h", "f", "A"]
)
@pytest.mark.timed
def test_ten_megabytes(unit) -> None:
    text = f"{HEADER}\n" + unit * (10_000_000 // len(unit))
    started = time.process_time()
    private_keys.contains(text)
    assert time.process_time() - started < 3
    tracemalloc.start()
    private_keys.contains(text)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 1_000_000
