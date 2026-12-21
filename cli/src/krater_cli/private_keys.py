"""Stops `krater inputs upload` and `--code` from sending a private key: a file such as
`id_ed25519` ends up in a code folder by accident, and the whole team can download a project's inputs.

Files go straight to storage, so Krater itself never sees them and the check has to be here. `PATTERN` is the same as
`krater.services.private_keys.PATTERN`; a test there keeps the two in step.
"""

from __future__ import annotations

import codecs
import os
import re
from collections.abc import Iterable

#: What may stand between the parts of a key: line breaks (real, or written as `\\n`), spaces and quote marks.
_GAP = r"(?:[\s\"'`>\u2018-\u201f]|\\{1,4}[nrt])"
#: A header line (`Comment: ...`), up to its line break. It never runs into another block, so a text full of first
#: lines stays quick to check. The two PEM headers may also share a line with the contents.
_HEADER = (
    r"(?:Proc-Type: ?4,ENCRYPTED|DEK-Info: ?[A-Z0-9-]{1,40},[0-9A-Fa-f]{16,64}(?![0-9A-Fa-f])"
    r"|(?!Proc-Type:|DEK-Info:)[A-Za-z][A-Za-z0-9-]{0,40}: "
    r"(?:(?!BEGIN )(?:[^\r\n\\]|\\(?!\\{0,3}[nr])))*(?=[\r\n]|\\{1,4}[nr]))"
)
PATTERN = (
    r"[-\u2010-\u2015]{2,5} ?BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)? ?[-\u2010-\u2015]{2,5}"
    rf"(?:{_GAP}|{_HEADER})*(?![0-9A-Fa-f]{{48}})[A-Za-z0-9+/]{{48}}"
    r"|b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/]{16}"
    rf"|PuTTY-User-Key-File-[0-9]+: ?[A-Za-z0-9@.-]+{_GAP}+Encryption:"
)
_KEY = re.compile(PATTERN)
#: A bigger file is data, not a key or a script with one in it, and reading datasets here would slow an upload.
MAX_BYTES = 1024 * 1024


class PrivateKeyFound(Exception):
    pass


def in_file(path: str) -> bool:
    if os.path.getsize(path) > MAX_BYTES:
        return False
    with open(path, "rb") as handle:
        data = handle.read()
    # Windows PowerShell's `>` writes UTF-16, with a byte order mark.
    encoding = "utf-16" if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8"
    return _KEY.search(data.decode(encoding, errors="replace")) is not None


def refuse(files: Iterable[tuple[str, str]]) -> None:
    """Raise `PrivateKeyFound` naming the files of `(local path, name)` that hold a private key."""
    found = [name for path, name in files if in_file(path)]
    if not found:
        return
    listed = ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
    raise PrivateKeyFound(
        f"Nothing was uploaded: there's a private key in {listed}. Everyone on the project's team could download it. "
        "Move it out of the folder. If the job needs a key, use `krater secrets set <project> NAME < keyfile`. "
        "If it's only a test key, add --allow-private-keys."
    )
