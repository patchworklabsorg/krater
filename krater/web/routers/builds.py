"""The build machine's API: `/build/v1/...`, called by `krater/compute/build_machine.py` on a machine that builds one
definition file (docs/compute/definition-files.md), never by a browser.

Authenticated by the build's ticket in `Authorization: Bearer` (never a query string), with no session and no CSRF
token. The script itself is public: it holds no secret, and the command Krater shows checks its sha256."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from krater.compute import auto_build, build_machine, definition_build, runner_api
from krater.compute.image_room import room_for
from krater.config import get_settings
from krater.db import get_session
from krater.services import definition_files
from krater.services.errors import NotAllowed, ValidationFailed
from krater.storage import StorageError, get_compute_store, get_job_image_store


def _enabled() -> None:
    if not definition_files.enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


router = APIRouter(prefix="/build/v1", include_in_schema=False, dependencies=[Depends(_enabled)])
Db = Annotated[Session, Depends(get_session)]


async def _body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (ValueError, RecursionError):  # the second for one that is too deep
        data = None
    return data if isinstance(data, dict) else {}


Body = Annotated[dict[str, Any], Depends(_body)]


@lru_cache
def script() -> tuple[str, str]:
    """The build script and its sha256."""
    content = Path(build_machine.__file__).read_bytes()
    return content.decode(), hashlib.sha256(content).hexdigest()


def _ticket(request: Request) -> str:
    scheme, _, ticket = request.headers.get("authorization", "").partition(" ")
    return ticket.strip() if scheme.lower() == "bearer" else ""


def _answer(session: Session, request: Request, act) -> JSONResponse:
    """`act(build, now)` for the ticket's build, as JSON. No answer says more about a ticket than that it fails."""
    now = datetime.now(UTC)
    try:
        answer = act(definition_build.authenticate(session, _ticket(request), now=now), now)
        session.commit()
    except NotAllowed as exc:
        session.rollback()
        return JSONResponse({"error": exc.message}, status_code=403)
    except ValidationFailed as exc:
        session.rollback()
        return JSONResponse({"error": "; ".join(exc.errors.values())}, status_code=422)
    except StorageError:
        session.rollback()
        return JSONResponse({"error": "Krater's storage didn't answer; try again."}, status_code=503)
    return JSONResponse(answer)


@router.get("/krater-build.py")
def build_script():
    return PlainTextResponse(script()[0], media_type="text/x-python")


@router.get("/definition")
def definition(request: Request, db_session: Db):
    return _answer(
        db_session,
        request,
        lambda build, now: {"content": build.definition.content, "sha256": build.definition.content_sha256},
    )


@router.post("/progress")
def progress(request: Request, db_session: Db, body: Body):
    """What a machine that Krater rented says it's doing (`auto_build.progress`)."""

    def act(build, now):
        auto_build.progress(db_session, build, body, now=now)
        return {"ok": True}

    return _answer(db_session, request, act)


@router.post("/upload")
def upload(request: Request, db_session: Db, body: Body):
    return _answer(
        db_session,
        request,
        lambda build, now: {
            "part_bytes": runner_api.PART_BYTES,
            "parts": definition_build.begin_upload(
                db_session,
                get_job_image_store(),
                build,
                body.get("size"),
                files=get_compute_store(),
                room=room_for(get_settings()),
                now=now,
            ),
        },
    )


@router.post("/complete")
def complete(request: Request, db_session: Db, body: Body):
    def act(build, now):
        definition_build.complete(db_session, get_job_image_store(), build, body.get("etags"))
        return {"ok": True}

    answer = _answer(db_session, request, act)
    if answer.status_code == status.HTTP_403_FORBIDDEN and definition_build.is_completed(db_session, _ticket(request)):
        return JSONResponse({"ok": True})  # sent again: the first answer got lost
    return answer


__all__ = ["router", "script"]
