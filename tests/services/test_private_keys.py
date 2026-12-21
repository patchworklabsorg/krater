"""Private keys are refused in everything members write, before it is stored (`krater.services.private_keys`)."""

from __future__ import annotations

import base64
import importlib.util
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from krater.config import get_settings
from krater.services import (
    application_edits,
    compute_jobs,
    private_keys,
    project_secrets,
    project_updates,
    projects,
    team_edits,
)
from krater.services.errors import ValidationFailed
from tests.factories import new_project
from tests.keys import body_line, private_key


@pytest.fixture
def key() -> str:
    return private_key()


def _refused(field: str, key: str, call) -> str:
    """Run `call`; assert it's refused on `field` without repeating the key. Returns the message."""
    with pytest.raises(ValidationFailed) as caught:
        call()
    assert field in caught.value.errors
    assert body_line(key) not in str(caught.value)
    assert "private key" in caught.value.errors[field]
    return caught.value.errors[field]


# -- What counts as a private key ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "form", "password"),
    [
        ("ed25519", "openssh", None),
        ("ed25519", "pkcs8", None),
        ("ed25519", "pkcs8", b"hunter22"),
        ("ec", "traditional", None),
        ("ec", "traditional", b"hunter22"),
        ("rsa", "openssh", None),
        ("rsa", "pkcs8", None),
        ("rsa", "traditional", None),
        ("rsa", "traditional", b"hunter22"),  # Proc-Type and DEK-Info headers
    ],
)
def test_every_kind_of_key_block_is_found(kind, form, password) -> None:
    key = private_key(kind, form, password=password)

    for shape, text in _shapes(key).items():
        assert private_keys.contains(text), shape


def test_an_openssh_key_without_its_first_line_is_found(key) -> None:
    assert private_keys.contains("\n".join(key.splitlines()[1:]))


def test_an_openssh_key_with_a_passphrase_is_found() -> None:
    # `cryptography` needs bcrypt to write one, so this is only its shape: the same block, naming its cipher.
    blob = b"openssh-key-v1\0" + b"\0\0\0\naes256-ctr" + b"\0\0\0\x06bcrypt" + bytes(range(200))
    body = base64.encodebytes(blob).decode()
    assert private_keys.contains(f"-----BEGIN OPENSSH PRIVATE KEY-----\n{body}")
    assert private_keys.contains(body)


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
        "one line": " ".join(lines),
        "a string per line": "\n".join(f'"{line}\\n"' for line in lines),
    }


def _putty(kind: str = "ssh-ed25519", encryption: str = "none") -> str:
    return (
        f"PuTTY-User-Key-File-3: {kind}\nEncryption: {encryption}\nComment: laptop\nPublic-Lines: 1\n{'B' * 64}\n"
        f"Private-Lines: 1\n{'A' * 64}\nPrivate-MAC: {'0a' * 32}\n"
    )


@pytest.mark.parametrize("shape", _shapes(""))
@pytest.mark.parametrize(
    "key", [_putty(), _putty("rsa2", "aes256-cbc"), _putty("ssh-ed25519-cert-v01@openssh.com")], ids=["", "aes", "cert"]
)
def test_a_putty_key_is_found_in_every_shape(key, shape) -> None:
    assert private_keys.contains(_shapes(key)[shape])


@pytest.mark.parametrize("headers", [0, 1, 40])
def test_a_pgp_key_is_found_whatever_its_headers(headers) -> None:
    comments = "".join(f"Comment: line {n} of a long note, C:\\keys and https://example.com\n" for n in range(headers))
    key = f"-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n{comments}\n{'lQOYBF' + 'A' * 58}\n"
    assert private_keys.contains(key)
    assert private_keys.contains("\n".join(f"> {line}" for line in key.splitlines()))
    assert private_keys.contains(key.replace("\n", "\\n"))


HEADER = "-----BEGIN PRIVATE KEY-----"
SHA = "bf8738c215fbe0e52e23e11bb463a16a8c2b7c8b"


@pytest.mark.parametrize(
    "text",
    [
        f"We look for `{HEADER}` in a repository, see https://example.com/patchwork/tools/scanner/rules/private/keys",
        f"We look for `{HEADER}` (scanner/rules/private/keys/openssh/and/pkcs8/and/all/the/others/too).",
        f"We look for {HEADER} since {SHA}",
        f"{HEADER} {SHA}",
        f"{HEADER}\n{SHA}\n",
        f"{HEADER}\n{SHA}{SHA[:24]}\n",  # a SHA-256
        f"The marker is '{HEADER}': PrivateKeyBlockScannerConfigurationFactoryBeanDefinitionReader finds it.",
        f"{HEADER}\n\nThen PrivateKeyBlockScannerConfigurationFactoryBeanDefinitionReader reads it.",
        "A file that starts with PuTTY-User-Key-File-3: is a PuTTY key. Encryption: we don't support it.",
    ],
)
def test_text_that_names_a_header_is_not_a_key(text) -> None:
    assert not private_keys.contains(text)


def test_public_keys_certificates_and_talk_of_keys_are_not() -> None:
    public = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    pem = public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    ssh = public.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    for text in (
        None,
        "",
        pem,
        ssh,
        pem.replace("PUBLIC KEY", "CERTIFICATE"),
        "Our scanner looks for `-----BEGIN PRIVATE KEY-----` in a repository.",
        "-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----",
        "We never store a private key.",
    ):
        assert not private_keys.contains(text)


@pytest.mark.parametrize(
    "unit",
    [
        f"{HEADER}\n",
        f"{HEADER} ",
        f"{HEADER}\nComment: a\n",
        f"Comment: {HEADER}\n",
        f"{HEADER}\\n",
        "Proc-Type: 4,ENCRYPTED ",
        "PuTTY-User-Key-File-3: ssh-ed25519\n",
        "DEK-Info: A," + "A" * 40 + "Comment: ",
        "-",
        "\\",
        " ",
        "\n",
        "A",
        "a-",
    ],
)
def test_a_megabyte_is_checked_quickly_whatever_it_repeats(unit) -> None:
    for start in ("", f"{HEADER}\n", f"{HEADER}\nComment: ", "PuTTY-User-Key-File-3: a"):
        text = start + unit * (1_000_000 // len(unit))
        started = time.process_time()
        private_keys.contains(text)
        assert time.process_time() - started < 0.5


def test_the_cli_looks_for_the_same_thing() -> None:
    path = Path(__file__).resolve().parents[2] / "cli" / "src" / "krater_cli" / "private_keys.py"
    spec = importlib.util.spec_from_file_location("cli_private_keys", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.PATTERN == private_keys.PATTERN


# -- The application ----------------------------------------------------------------------------------------------

ANSWERS = (
    "title",
    "experience",
    "write_up",
    "affiliation_detail",
    "compute_use",
    "training_data",
    "open_source_obstacles",
)


@pytest.mark.parametrize("field", ANSWERS)
def test_an_application_answer_is_refused(db_session, member, key, field) -> None:
    _refused(field, key, lambda: new_project(db_session, member, **{field: f"Hi.\n{key}"}))

    project = new_project(db_session, member, title="Rover", write_up="Plan.")
    _refused(field, key, lambda: projects.update_draft(db_session, member, project=project, **{field: key}))
    assert project.title == "Rover" and project.current_revision.write_up == "Plan."


def test_links_and_tags_split_into_lines_are_refused(db_session, member, key) -> None:
    project = new_project(db_session, member, title="Rover")
    lines = key.splitlines()
    for given in ({"links": lines}, {"links": lines[1:]}, {"tags": lines}):
        field = next(iter(given))
        _refused(field, key, lambda given=given: projects.update_draft(db_session, member, project=project, **given))


def test_edits_in_review_are_refused(db_session, member, reviewer, key) -> None:
    project = new_project(db_session, member, title="Rover", write_up="Plan.", budget_requested_cents=1_000)
    projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision

    _refused(
        "note",
        key,
        lambda: team_edits.edit(db_session, member, project, changes={"compute_use": "More training."}, note=key),
    )
    posted = application_edits.values_of(project, revision)
    _refused(
        "experience",
        key,
        lambda: application_edits.edit(
            db_session, reviewer, project, posted=posted | {"experience": key}, reason="Typo."
        ),
    )
    _refused(
        "reason",
        key,
        lambda: application_edits.edit(db_session, reviewer, project, posted=posted | {"title": "New"}, reason=key),
    )


def test_a_withdrawal_reason_is_refused(db_session, member, key) -> None:
    project = new_project(db_session, member, title="Rover")
    _refused("reason", key, lambda: projects.withdraw(db_session, member, project=project, reason=key))


# -- Updates, jobs, secrets -----------------------------------------------------------------------------------------


def test_updates_and_topup_reasons_are_refused(key) -> None:
    assert "body" in project_updates._body_errors(key, required=True)
    assert "body" in project_updates._body_errors(key, required=False)


@pytest.mark.parametrize("field", ["name", "command", "workspace_name"])
def test_a_job_is_refused_and_points_to_the_projects_secrets(key, field) -> None:
    given = {"name": "train", "command": "python train.py"} | {field: f"echo '{key}' > ~/.ssh/id"}
    spec = compute_jobs.JobSpec(
        image="ubuntu:24.04", target_microusd=1, max_microusd=1, gpu_names=("RTX 4090",), **given
    )
    message = _refused(field, key, lambda: compute_jobs.validate_spec(spec, cap_cents=100))
    assert "project's secrets" in message


def test_a_projects_secret_may_hold_a_private_key(db_session, member, key) -> None:
    project = new_project(db_session, member, title="Rover")
    settings = get_settings().model_copy(update={"project_secrets_key": Fernet.generate_key().decode()})
    secret = project_secrets.set_secret(
        db_session, member, project=project, name="DEPLOY_KEY", value=key, settings=settings
    )
    assert secret.name == "DEPLOY_KEY"
