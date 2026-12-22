"""The part of the Docker Registry HTTP API that `docker pull` by digest uses, for machines pulling their job's image
(docs/compute/images.md, "Private pulls").

Read only, with HTTP Basic logins (`krater.compute.pull_login`), each good for one image. A manifest comes from here; a
blob is a redirect to a short-lived presigned URL, so no layer passes through the portal.
"""

from __future__ import annotations

import base64
import binascii
import logging
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from krater.compute import image_copy, pull_login
from krater.config import Settings, get_settings
from krater.db import get_session
from krater.models import ComputeInstance, ImageCopy
from krater.registry import MAX_MANIFEST_BYTES
from krater.services.errors import NotAllowed
from krater.storage import StorageError, get_job_image_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v2", include_in_schema=False)

#: How long a machine has to begin a layer's download. Storage doesn't cut off one that has begun.
BLOB_URL_SECONDS = 300
_HEADERS = {"Docker-Distribution-Api-Version": "registry/2.0", "Cache-Control": "no-store"}


def _error(status: int, code: str, message: str, **headers: str) -> JSONResponse:
    body = {"errors": [{"code": code, "message": message}]}
    return JSONResponse(body, status_code=status, headers={**_HEADERS, **headers})


def _credentials(request: Request) -> tuple[str, str]:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic" or len(value) > 1000:
        return "", ""
    try:
        user, _, password = base64.b64decode(value, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return "", ""
    return user, password


def _image(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ImageCopy | Response:
    """The image the request's login may pull, or the answer that refuses it."""
    try:
        instance = pull_login.authenticate(session, *_credentials(request), now=datetime.now(UTC))
    except NotAllowed as exc:
        # With imports turned off, the machines that are pulling already still finish.
        if not settings.compute_image_imports:
            return _error(404, "UNSUPPORTED", "Krater serves no images here.")
        return _error(401, "UNAUTHORIZED", exc.message, **{"WWW-Authenticate": 'Basic realm="Krater images"'})
    request.state.instance = instance
    return instance.job.image_copy


def _note(request: Request, session: Session, *, served: bool) -> None:
    """Record on the machine whether Krater gave it what it asked for: the scheduler can't tell otherwise, since a
    provider may say nothing about a pull."""
    now = datetime.now(UTC)
    values = {"pull_served_at": now} if served else {"pull_failed_at": now}
    session.execute(sa.update(ComputeInstance).where(ComputeInstance.id == request.state.instance.id).values(values))
    session.commit()


Image = Annotated[ImageCopy | Response, Depends(_image)]


def _unless_in(image: ImageCopy, name: str, digest: str, known: dict, code: str) -> Response | None:
    """The refusal of a request for anything but the login's image, or for what that image doesn't have. The second is
    a 404, as the OCI specification says: Docker 29 also asks for signatures (`/referrers/`, then a `sha256-...` tag),
    and gives up the whole pull on any other answer."""
    if name != image.id.hex:
        return _error(403, "DENIED", f"{pull_login.REFUSED} that image.")
    return None if digest in known else _error(404, code, "The image has no such part.")


@router.get("/")
def version(image: Image):
    """What `docker login` asks, to check the login."""
    return image if isinstance(image, Response) else JSONResponse({}, headers=_HEADERS)


@router.api_route("/images/{name}/manifests/{digest}", methods=["GET", "HEAD"])
def manifest(name: str, digest: str, request: Request, image: Image, session: Annotated[Session, Depends(get_session)]):
    if isinstance(image, Response):
        return image
    if refused := _unless_in(image, name, digest, image.manifests, "MANIFEST_UNKNOWN"):
        return refused
    try:
        body = get_job_image_store().read_prefix(image_copy.blob_key(image.project_id, digest), MAX_MANIFEST_BYTES)
    except StorageError:
        body = None
    if body is None:
        logger.warning("krater.image_registry: couldn't read a manifest of image copy %s", image.id)
        _note(request, session, served=False)
        return _error(503, "UNAVAILABLE", "Krater can't read the image now.")
    _note(request, session, served=True)
    headers = {**_HEADERS, "Docker-Content-Digest": digest, "Content-Length": str(len(body))}
    content = b"" if request.method == "HEAD" else body
    return Response(content, media_type=image.manifests[digest], headers=headers)


@router.api_route("/images/{name}/blobs/{digest}", methods=["GET", "HEAD"])
def blob(name: str, digest: str, request: Request, image: Image):
    if isinstance(image, Response):
        return image
    if refused := _unless_in(image, name, digest, image.blobs, "BLOB_UNKNOWN"):
        return refused
    if request.method == "HEAD":
        size = str(image.blobs[digest])
        return Response(headers={**_HEADERS, "Docker-Content-Digest": digest, "Content-Length": size})
    url = get_job_image_store().presign_download(
        image_copy.blob_key(image.project_id, digest), expires=BLOB_URL_SECONDS
    )
    return RedirectResponse(url, status_code=307, headers=_HEADERS)
