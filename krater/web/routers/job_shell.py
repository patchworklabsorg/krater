"""What the shell gateway asks Krater (docs/compute/shell.md): to use up a ticket. Nothing else.

The ticket is the only authority, in `Authorization: Bearer` and never in an address. It works once, for one side of one
session, so a gateway that is taken over learns no more than what goes through it, which is ssh.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from krater.compute import job_shell
from krater.db import get_session
from krater.services.errors import NotAllowed
from krater.web.routers.runner import _body, _token

router = APIRouter(prefix="/shell/v1", include_in_schema=False)


@router.post("/accept")
def accept(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    body: Annotated[dict[str, Any], Depends(_body)],
) -> JSONResponse:
    try:
        answer = job_shell.accept(db_session, _token(request), str(body.get("side", "")), now=datetime.now(UTC))
    except NotAllowed as exc:
        db_session.rollback()
        return JSONResponse({"error": exc.message}, status_code=403)
    db_session.commit()
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


__all__ = ["router"]
