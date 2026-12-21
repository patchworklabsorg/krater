"""Keeps private keys out of what members write in Krater.

Members sometimes paste an SSH or TLS private key into an answer, an update or a job's command, where the team,
reviewers and (for a completed project's write-up) everyone can read it. The services that store that text ask here
first and refuse it, before anything is saved. The message never repeats the value.

What counts is a key itself: a PEM, OpenSSH, PGP or PuTTY private key block with its contents, encrypted or not, on
several lines or on one with `\\n` in it. Naming the header line alone (`-----BEGIN PRIVATE KEY-----` in a sentence) is
fine, and so is a public key or a certificate. Project secrets are where a job's key belongs, so they are never
checked. Files don't pass through the portal: the CLI has its own copy of this check (`krater_cli.private_keys`;
`tests/services/test_private_keys.py` keeps the two in step).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from krater.services.errors import ValidationFailed

#: What may stand between the parts of a key: line breaks (real, or written as `\\n`), spaces and quote marks.
_GAP = r"(?:[\s\"'`>\u2018-\u201f]|\\{1,4}[nrt])"
#: A header line (`Comment: ...`), up to its line break. It never runs into another block, so a text full of first
#: lines stays quick to check. The two PEM headers may also share a line with the contents.
_HEADER = (
    r"(?:Proc-Type: ?4,ENCRYPTED|DEK-Info: ?[A-Z0-9-]{1,40},[0-9A-Fa-f]{16,64}(?![0-9A-Fa-f])"
    r"|(?!Proc-Type:|DEK-Info:)[A-Za-z][A-Za-z0-9-]{0,40}: "
    r"(?:(?!BEGIN )(?:[^\r\n\\]|\\(?!\\{0,3}[nr])))*(?=[\r\n]|\\{1,4}[nr]))"
)
#: A block's first line, whatever kind of key it names, then its contents: a line's worth of base64 with nothing but
#: gaps and headers before it. So a sentence that names the first line is fine, whatever follows, and so is a commit's
#: hash (it's all hex). An editor may turn the hyphens into dashes. The last two find an OpenSSH key whose first line
#: was left out (every one starts with this base64) and a PuTTY key file.
PATTERN = (
    r"[-\u2010-\u2015]{2,5} ?BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)? ?[-\u2010-\u2015]{2,5}"
    rf"(?:{_GAP}|{_HEADER})*(?![0-9A-Fa-f]{{48}})[A-Za-z0-9+/]{{48}}"
    r"|b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/]{16}"
    rf"|PuTTY-User-Key-File-[0-9]+: ?[A-Za-z0-9@.-]+{_GAP}+Encryption:"
)
_KEY = re.compile(PATTERN)

FOUND = (
    "This contains a private key. Remove it, and replace that key with a new one: a private key that has been pasted "
    "somewhere is no longer safe."
)
#: For what a job runs, where the member may need the key on the machine.
FOUND_IN_JOB = (
    f"{FOUND} If the job needs a key, add the new one to the project's secrets with `krater secrets set`, and read it "
    "from the environment."
)


def contains(text: str | None) -> bool:
    return bool(text) and _KEY.search(text) is not None


def errors(fields: Mapping[str, str | Iterable[str] | None], *, message: str = FOUND) -> dict[str, str]:
    """Field name -> `message` for each of `fields` that holds a private key. A list is read as its lines, since a
    pasted key is split into one entry per line."""
    return {
        name: message
        for name, value in fields.items()
        if contains(value if value is None or isinstance(value, str) else "\n".join(value))
    }


def refuse(fields: Mapping[str, str | Iterable[str] | None], *, message: str = FOUND) -> None:
    """Raise `ValidationFailed` on every field that holds a private key."""
    if found := errors(fields, message=message):
        raise ValidationFailed(found)


__all__ = ["FOUND", "FOUND_IN_JOB", "PATTERN", "contains", "errors", "refuse"]
