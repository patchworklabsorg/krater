"""`/admin/drafts`: every proposal and amendment a team hasn't submitted, with what would stop a submit now
(`krater.services.drafts`). Admins only."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.services import drafts
from krater.services.actor import Actor
from krater.weave import WeaveClient, get_weave_client
from krater.web.deps import require_admin
from krater.web.templates import templates

router = APIRouter()


@router.get("/admin/drafts")
def drafts_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    page: int = 1,
):
    overview = drafts.overview(db_session, actor, weave_client, page=page)
    return templates.TemplateResponse(request, "admin/drafts.html", {"overview": overview, "rows": overview.rows})


__all__ = ["router"]
