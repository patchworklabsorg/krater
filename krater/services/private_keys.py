"""Keeps private keys out of what members write in Krater.

Members sometimes paste an SSH or TLS private key into an answer, an update or a job's command, where the team,
reviewers and (for a completed project's write-up) everyone can read it. The services that store that text ask here
first and refuse it, before anything is saved. The message never repeats the value.

What counts is a key itself: a PEM, OpenSSH, PGP or PuTTY private key block with its contents, encrypted or not, on
several lines or on one with `\\n` in it. Naming the header line alone (`-----BEGIN PRIVATE KEY-----` in a sentence) is
fine, and so is a public key or a certificate. Project secrets are where a job's key belongs, so they are never
checked. Files don't pass through the portal: the CLI has its own copy of this check (`krater_cli.private_keys`;
`tests/services/test_private_key_scan.py` keeps the two in step).
"""

from __future__ import annotations

import re
from collections.abc import Container, Iterable, Mapping

from krater.services.errors import ValidationFailed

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

FOUND = (
    "This contains a private key. Remove it, and replace that key with a new one: a private key that has been pasted "
    "somewhere is no longer safe."
)
#: For what a job runs, where the member may need the key on the machine.
FOUND_IN_JOB = (
    f"{FOUND} If the job needs a key, add the new one to the project's secrets with `krater secrets set`, and read it "
    "from the environment."
)


def errors(
    fields: Mapping[str, str | Iterable[str] | None], *, message: str = FOUND, refused: Container[str] = ()
) -> dict[str, str]:
    """Field name -> `message` for each of `fields` that holds a private key. A list is read as its lines, since a
    pasted key is split into one entry per line. A field in `refused` has a problem already, such as its length, and
    isn't read."""
    return {
        name: message
        for name, value in fields.items()
        if name not in refused and contains(value if value is None or isinstance(value, str) else "\n".join(value))
    }


def refuse(fields: Mapping[str, str | Iterable[str] | None], *, message: str = FOUND) -> None:
    """Raise `ValidationFailed` on every field that holds a private key."""
    if found := errors(fields, message=message):
        raise ValidationFailed(found)


__all__ = ["FOUND", "FOUND_IN_JOB", "contains", "errors", "refuse"]
