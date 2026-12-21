"""Stops `krater inputs upload` and `--code` from sending a private key: a file such as
`id_ed25519` ends up in a code folder by accident, and the whole team can download a project's inputs.

Files go straight to storage, so Krater itself never sees them and the check has to be here. The scan is a copy of
the one in `krater.services.private_keys`; `tests/services/test_private_key_scan.py` keeps the two the same.
"""

from __future__ import annotations

import codecs
import os
import re
from collections.abc import Iterable

#: A bigger file is data, not a key or a script with one in it, and reading datasets here would slow an upload.
MAX_BYTES = 1024 * 1024


class PrivateKeyFound(Exception):
    pass


# -- The scan (the same in `krater.services.private_keys` and `krater_cli.private_keys`) ------------------------------
# It finds where a key may start, then steps through a bounded piece of the text after it. No pattern here repeats a
# group over the text, and a piece ends where the next key may start, so time grows with the text's length only and
# memory doesn't grow at all, whatever the text repeats.

#: Where a private key may start: a block's first line (an editor may turn its hyphens into dashes), a PuTTY key
#: file's, or the contents of an OpenSSH key, which always start with this base64: that's a key by itself.
_START = re.compile(
    r"(?P<block>[-\u2010-\u2015]{2,5} ?BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)? ?[-\u2010-\u2015]{2,5})"
    r"|(?P<putty>PuTTY-User-Key-File-[0-9]{1,3}: ?[A-Za-z0-9@.-]{1,80})"
    r"|(?P<openssh>b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/]{16})"
)
#: The most text read after a first line. A PGP key's headers can hold a long comment.
_WINDOW = 8192
#: A line's worth of base64. Not all hex: a commit's hash after a first line isn't a key.
_CONTENTS = re.compile(r"(?![0-9A-Fa-f]{48})[A-Za-z0-9+/]{48}")
_PUTTY_CONTENTS = re.compile(r"Encryption:")
#: What may stand before the contents, one step at a time.
_STEP = re.compile(
    r"[\s\"'`>\u2018-\u201f]+"  # spaces, line breaks and quote marks
    r"|\\+[nrt]?"  # a line break written as `\n`, a shell line's last backslash
    r"|(?<=[\r\n])[-+]"  # a diff's line
    r"|[+,](?=[ \t\r\n]{0,80}[\"'`])"  # between the strings of a list or a sum
    r"|Proc-Type: ?4,ENCRYPTED|DEK-Info: ?[A-Z0-9-]{1,40},[0-9A-Fa-f]{16,64}(?![0-9A-Fa-f])"
)
_HEADER_NAME = re.compile(r"(?P<pgp>(?:Version|Comment|MessageID|Hash|Charset): ?)|[A-Za-z][A-Za-z0-9-]{0,40}: ")
_LINE_END = re.compile(r"[\r\n]|\\{1,4}[nr]")
#: In a PGP header's value: the contents, when the whole key is on one line.
_CONTENTS_IN_VALUE = re.compile(r"(?<![^\s\"'`])" + _CONTENTS.pattern)


def _leads_to(contents: re.Pattern[str], piece: str) -> bool:
    """Whether `piece`, the text after a key's first line, reaches `contents` past nothing but steps and headers."""
    at = 0
    while at < len(piece):
        if contents.match(piece, at):
            return True
        if step := _STEP.match(piece, at):
            at = step.end()
            continue
        header = _HEADER_NAME.match(piece, at)
        if header is None:
            return False
        line_end = _LINE_END.search(piece, header.end())
        end = line_end.start() if line_end else len(piece)
        if header["pgp"]:
            value = piece[header.end() : end].partition("-----")[0]  # not past the block's last line
            if _CONTENTS_IN_VALUE.search(value):
                return True
        if line_end is None:
            return False
        at = end
    return False


def contains(text: str | None) -> bool:
    """Whether `text` holds a private key."""
    starts = _START.finditer(text or "")
    start = next(starts, None)
    while start is not None:
        if start["openssh"]:
            return True
        following = next(starts, None)
        end = min(start.end() + _WINDOW, following.start() if following else len(text))
        if _leads_to(_PUTTY_CONTENTS if start["putty"] else _CONTENTS, text[start.end() : end]):
            return True
        start = following
    return False


# -- End of the scan -------------------------------------------------------------------------------------------------


def in_file(path: str) -> bool:
    if os.path.getsize(path) > MAX_BYTES:
        return False
    with open(path, "rb") as handle:
        data = handle.read()
    # Windows PowerShell's `>` writes UTF-16, with a byte order mark.
    encoding = "utf-16" if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8"
    return contains(data.decode(encoding, errors="replace"))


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
