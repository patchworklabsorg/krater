"""Keep a message's texts within Slack's limits.

Slack refuses a whole message when one text in it is too long (`invalid_blocks`). A long rejection reason did that: the
team never heard the outcome, and the review message kept its Approve and Reject buttons. The start of a long text
is worth more than no message, and the project page has all of it.
"""

from __future__ import annotations

import re

#: Slack's limits for one text object: in a section or a context, and in a section's fields.
MAX_TEXT, MAX_FIELD = 3000, 2000
_CUT = " …"
#: The start of an escaped character (`&amp;`) or of a link (`<https://…|name>`) that a cut left without its end.
_HALF = re.compile(r"&[a-z]{0,4}$|<[^>]*$")


def _fit(text: dict, most: int) -> dict:
    said = text.get("text") or ""
    if len(said) <= most:
        return text
    return {**text, "text": _HALF.sub("", said[: most - len(_CUT)]).rstrip() + _CUT}


def fit(blocks: list[dict]) -> list[dict]:
    """`blocks`, each text of a section or a context cut to what Slack takes."""
    fitted = []
    for block in blocks:
        if isinstance(block.get("text"), dict):
            block = {**block, "text": _fit(block["text"], MAX_TEXT)}
        if "fields" in block:
            block = {**block, "fields": [_fit(field, MAX_FIELD) for field in block["fields"]]}
        if block.get("type") == "context":
            block = {**block, "elements": [_fit(e, MAX_TEXT) if "text" in e else e for e in block["elements"]]}
        fitted.append(block)
    return fitted


__all__ = ["MAX_FIELD", "MAX_TEXT", "fit"]
