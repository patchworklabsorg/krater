"""Stops `krater inputs upload` and `--code` from sending a private key: a file such as
`id_ed25519` ends up in a code folder by accident, and the whole team can download a project's inputs.

Files go straight to storage, so Krater itself never sees them and the check has to be here. `PATTERN` is the same as
`krater.services.private_keys.PATTERN`; a test there keeps the two in step.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable

PATTERN = (
    r"[-\u2010-\u2015]{2,5} ?BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)? ?[-\u2010-\u2015]{2,5}"
    r"[\s\S]{0,200}?[A-Za-z0-9+/]{32}"
    r"|b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/]{16}"
    r"|PuTTY-User-Key-File-[0-9]+: ?[A-Za-z0-9-]+\s{1,4}Encryption:"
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
        return _KEY.search(handle.read().decode("utf-8", errors="replace")) is not None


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
