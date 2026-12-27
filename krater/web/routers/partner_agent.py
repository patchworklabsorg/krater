"""The partner agent's API: `/partner/v1/...`, called by the agent on a partner machine, never by a browser.

Authenticated by the machine's own token in `Authorization: Bearer`, or the site's to ask for one, with no session and
no CSRF token. Answers JSON.
See `krater.partner.agent`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from krater.compute.launch import runner_sha256
from krater.config import Settings, get_settings
from krater.db import get_session
from krater.partner.agent import ask_for_token
from krater.partner.agent import parts as agent_parts
from krater.partner.agent import poll as agent_poll
from krater.partner.agent import source as agent_source
from krater.partner.sites import SitesError, current
from krater.services.errors import NotAllowed, ValidationFailed
from krater.storage import get_job_image_store
from krater.worker.app import kick_compute

router = APIRouter(prefix="/partner/v1", include_in_schema=False)


def _token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


async def _body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (ValueError, RecursionError):  # the second for one that is too deep
        data = None
    return data if isinstance(data, dict) else {}


@router.post("/poll")
def poll(
    request: Request,
    body: Annotated[dict[str, Any], Depends(_body)],
    db_session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    try:
        sites = current(settings.partner_sites_file)
    except SitesError:
        return JSONResponse({"error": "Partner compute isn't set up here."}, status_code=503)
    try:
        answer = agent_poll(
            db_session,
            sites,
            _token(request),
            body,
            store=get_job_image_store(),
            now=datetime.now(UTC),
            runner_sha256=runner_sha256(settings.compute_runner_binary_path),
            freed=kick_compute,
        )
    except NotAllowed as exc:
        return JSONResponse({"error": exc.message}, status_code=403)
    except ValidationFailed as exc:
        return JSONResponse({"error": "invalid", "fields": exc.errors}, status_code=422)
    # The answer holds a runner's token and links to private images.
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


@router.post("/source")
def source(
    request: Request,
    body: Annotated[dict[str, Any], Depends(_body)],
    db_session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    """Where the agent gets a file of a model from: another machine of the site, or storage."""
    try:
        answer = agent_source(
            db_session, current(settings.partner_sites_file), _token(request), body, now=datetime.now(UTC)
        )
    except SitesError:
        return JSONResponse({"error": "Partner compute isn't set up here."}, status_code=503)
    except NotAllowed as exc:
        return JSONResponse({"error": exc.message}, status_code=403)
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


@router.post("/parts")
def parts(
    request: Request,
    body: Annotated[dict[str, Any], Depends(_body)],
    db_session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    """The parts of a file that the agent gets from storage."""
    try:
        answer = agent_parts(
            db_session, get_job_image_store(), current(settings.partner_sites_file), _token(request), body
        )
    except SitesError:
        return JSONResponse({"error": "Partner compute isn't set up here."}, status_code=503)
    except NotAllowed as exc:
        return JSONResponse({"error": exc.message}, status_code=403)
    except ValidationFailed as exc:
        return JSONResponse({"error": "invalid", "fields": exc.errors}, status_code=422)
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


@router.post("/token")
def token(
    request: Request,
    body: Annotated[dict[str, Any], Depends(_body)],
    db_session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    """The agent asks for a token of its machine's own. The body has only the token's sha256, and the answer none."""
    try:
        sites = current(settings.partner_sites_file)
    except SitesError:
        return JSONResponse({"error": "Partner compute isn't set up here."}, status_code=503)
    try:
        return JSONResponse(ask_for_token(db_session, sites, _token(request), body, now=datetime.now(UTC)))
    except NotAllowed as exc:
        return JSONResponse({"error": exc.message}, status_code=403)
    except ValidationFailed as exc:
        return JSONResponse({"error": "invalid", "fields": exc.errors}, status_code=422)
