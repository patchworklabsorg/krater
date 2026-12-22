"""Stash's events: `POST /stash/events`.

No CSRF, no session: Stash signs each request with the secret the two share (`krater.stash.signature`), and that is the
only authentication. The route keeps the event and answers at once; the worker reads the archive or the follow back from
Stash (`krater.services.stash_events`). A blank `KRATER_STASH_EVENTS_SECRET` turns the endpoint off: 404.
"""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from krater.config import Settings, get_settings
from krater.db import get_session
from krater.services import stash_events
from krater.stash.signature import verify_stash_signature
from krater.worker.app import kick_stash_archiving

router = APIRouter()

#: An event is a few hundred bytes. Anyone can post here, so little is read before the signature is checked.
MAX_EVENT_BYTES = 64 * 1024


async def signed_body(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> bytes:
    """The raw body of a request Stash signed. 404 while events are off, 413 for a body that is no event, and 401 for
    anything wrong with the signature or the timestamp, without saying what."""
    if not settings.stash_events_secret:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_EVENT_BYTES:
            raise HTTPException(status_code=413, detail="too large")
    if not verify_stash_signature(
        secret=settings.stash_events_secret,
        timestamp=request.headers.get("X-Stash-Timestamp"),
        body=bytes(body),
        signature=request.headers.get("X-Stash-Signature"),
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    return bytes(body)


# A plain `def`, so it runs in the threadpool: it writes to the database.
@router.post("/stash/events", include_in_schema=False)
def receive(
    body: Annotated[bytes, Depends(signed_body)],
    db_session: Annotated[Session, Depends(get_session)],
) -> Response:
    try:
        event = json.loads(body)
        if not isinstance(event, dict):
            raise ValueError("not an event")
        new = stash_events.record(db_session, event)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="not an event") from exc
    db_session.commit()
    if new:
        kick_stash_archiving()
    # The same answer for an event that is new, repeated or of an unknown type: Stash has nothing more to send.
    return Response(status_code=status.HTTP_204_NO_CONTENT)


__all__ = ["MAX_EVENT_BYTES", "router"]
