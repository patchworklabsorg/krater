"""`krater.stash.signature`: the check of an event's signature and timestamp."""

from __future__ import annotations

import time

import pytest

from krater.stash import signature as signature_module
from krater.stash.signature import MAX_TIMESTAMP_SKEW_SECONDS, verify_stash_signature

SECRET = "a-secret-of-at-least-thirty-two-characters"
BODY = b'{"id":"evt_1"}'
TIMESTAMP = "1766400000"
#: Made with the Ruby call in Stash's docs/api.md, "Verify an event", so the two sides agree on the format.
SIGNATURE = "sha256=adf9ad6ad0e20ca62a9f0bdf70edbb75b74c8c203b521b9f7aeb5bc282dd78d1"


@pytest.fixture(autouse=True)
def _now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signature_module.time, "time", lambda: float(TIMESTAMP))


def _verify(**changes) -> bool:
    return verify_stash_signature(
        **{"secret": SECRET, "timestamp": TIMESTAMP, "body": BODY, "signature": SIGNATURE, **changes}
    )


def test_a_signature_made_as_stash_does_checks_out() -> None:
    assert _verify()


@pytest.mark.parametrize(
    "changes",
    [
        {"secret": "another-secret-of-thirty-two-characters"},
        {"secret": ""},
        {"body": BODY + b" "},
        {"timestamp": "1766400001"},  # inside the window, but not the one that was signed
        {"timestamp": None},
        {"timestamp": ""},
        {"timestamp": "soon"},
        {"timestamp": "-1766400000"},
        {"timestamp": "9" * 400},
        {"signature": None},
        {"signature": ""},
        {"signature": SIGNATURE.removeprefix("sha256=")},
        {"signature": SIGNATURE.upper()},
        {"signature": "sha256=\u00e9"},  # `hmac.compare_digest` raises on a str that isn't ASCII
    ],
)
def test_anything_else_does_not(changes: dict) -> None:
    assert not _verify(**changes)


@pytest.mark.parametrize("sign", [1, -1])
def test_the_timestamp_has_five_minutes_either_way(monkeypatch: pytest.MonkeyPatch, sign: int) -> None:
    monkeypatch.setattr(time, "time", lambda: float(TIMESTAMP) + sign * MAX_TIMESTAMP_SKEW_SECONDS)
    assert _verify()
    monkeypatch.setattr(time, "time", lambda: float(TIMESTAMP) + sign * (MAX_TIMESTAMP_SKEW_SECONDS + 1))
    assert not _verify()
