"""HTTP-level tests for POST /stash/events: the signature is the only way in, an event counts once, and the route
answers at once: it asks Stash nothing and leaves the read-back to the worker (`tests/stash/test_events.py`)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import krater.web.routers.stash_events as route_module
from krater.config import get_settings
from krater.models import StashEvent

SECRET = "a-stash-events-secret-of-more-than-32-characters"
EVENT = {
    "id": "evt_4k8xJm2pN9qW",
    "type": "archive.finished",
    "created_at": "2026-12-22T05:01:12Z",
    "data": {"archive": "arc_1", "status": "partial", "problem": "not_public", "follow": "fol_1"},
}


@pytest.fixture(autouse=True)
def kicks(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Turns the endpoint on, and collects the worker kicks."""
    kicked: list[bool] = []
    monkeypatch.setattr(get_settings(), "stash_events_secret", SECRET)
    monkeypatch.setattr(route_module, "kick_stash_archiving", lambda: kicked.append(True))
    return kicked


def _post(client: TestClient, event: object, *, secret: str = SECRET, age: int = 0, body: bytes | None = None):
    body = json.dumps(event).encode() if body is None else body
    timestamp = str(int(time.time()) - age)
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Stash-Event": "archive.finished",
        "X-Stash-Event-Id": "evt_4k8xJm2pN9qW",
        "X-Stash-Timestamp": timestamp,
        "X-Stash-Signature": f"sha256={digest}",
    }
    return client.post("/stash/events", content=body, headers=headers)


def _events(db_session: Session) -> list[StashEvent]:
    return list(db_session.scalars(sa.select(StashEvent)))


def test_a_signed_event_is_kept_for_the_worker(client: TestClient, db_session: Session, kicks: list[bool]) -> None:
    response = _post(client, EVENT)

    assert (response.status_code, response.content) == (204, b"")
    [event] = _events(db_session)
    assert (event.id, event.type, event.archive_id, event.follow_id, event.handled_at) == (
        "evt_4k8xJm2pN9qW",
        "archive.finished",
        "arc_1",
        "fol_1",
        None,
    )
    assert kicks == [True]


def test_the_same_event_again_is_dropped(client: TestClient, db_session: Session, kicks: list[bool]) -> None:
    assert [_post(client, EVENT).status_code for _ in range(2)] == [204, 204]
    assert len(_events(db_session)) == 1
    assert kicks == [True]


@pytest.mark.parametrize("bad", [{"secret": "wrong"}, {"age": 301}, {"age": -400}])
def test_a_bad_signature_or_timestamp_is_refused(
    client: TestClient, db_session: Session, kicks: list[bool], bad: dict
) -> None:
    response = _post(client, EVENT, **bad)

    assert (response.status_code, response.json()) == (401, {"detail": "Unauthorized"})
    assert (_events(db_session), kicks) == ([], [])


def test_an_unsigned_event_is_refused(client: TestClient, db_session: Session) -> None:
    assert client.post("/stash/events", json=EVENT).status_code == 401
    assert _events(db_session) == []


def test_a_blank_secret_turns_the_endpoint_off(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "stash_events_secret", "")
    assert _post(client, EVENT, secret="").status_code == 404


def test_a_large_body_is_refused(client: TestClient) -> None:
    assert _post(client, None, body=b" " * (route_module.MAX_EVENT_BYTES + 1)).status_code == 413


def test_an_unknown_type_is_ignored(client: TestClient, db_session: Session, kicks: list[bool]) -> None:
    assert _post(client, {**EVENT, "type": "archive.painted"}).status_code == 204
    assert (_events(db_session), kicks) == ([], [])


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"\xff",
        b"[" * 60_000,
        b'{"type":"archive.finished"}',
        b'{"id":"evt_1"}',
        b'{"id":7,"type":"archive.finished"}',
        b'{"id":"' + b"e" * 65 + b'","type":"archive.finished"}',
        b'{"id":"evt_\\ud800","type":"archive.finished"}',
        b'{"id":"evt_\\u0000","type":"archive.finished"}',
    ],
)
def test_a_signed_body_that_is_no_event_is_a_400(client: TestClient, kicks: list[bool], body: bytes) -> None:
    assert _post(client, None, body=body).status_code == 400
    assert kicks == []


def test_an_event_without_ids_is_taken(client: TestClient, db_session: Session) -> None:
    assert _post(client, {**EVENT, "data": None}).status_code == 204
    [event] = _events(db_session)
    assert (event.archive_id, event.follow_id) == (None, None)
