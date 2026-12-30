"""Krater's Help pages (`/help`): the guides in docs/guides, rendered. The members' guides are public, so
somebody can read them before signing in or applying. The others are listed and served only to reviewers and admins,
and one marked `admins_only` only to admins (`Guide.readable_by`). Anybody else gets 404."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse

from krater.models import User
from krater.services import users as user_service
from krater.web import help_docs
from krater.web.deps import current_user
from krater.web.templates import templates

router = APIRouter()


def _may_read(user: User | None, guide: help_docs.Guide) -> bool:
    # Display only (cached roles), like the top bar: these pages change nothing.
    actor = user_service.cached_actor(user) if user is not None else None
    return guide.readable_by(
        is_reviewer=actor is not None and actor.is_reviewer, is_admin=actor is not None and actor.is_admin
    )


@router.get("/help", response_class=HTMLResponse)
def help_index(request: Request, user: Annotated[User | None, Depends(current_user)]) -> HTMLResponse:
    guides = [g for g in help_docs.index() if _may_read(user, g.guide)]
    return templates.TemplateResponse(
        request,
        "help/index.html",
        {
            "members": [g for g in guides if g.guide.audience == "members"],
            "admins": [g for g in guides if g.guide.audience == "admins"],
        },
    )


@router.get("/help/{slug}", response_class=HTMLResponse)
def help_guide(request: Request, slug: str, user: Annotated[User | None, Depends(current_user)]) -> HTMLResponse:
    rendered = help_docs.render(slug)
    if rendered is None or not _may_read(user, rendered.guide):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return templates.TemplateResponse(request, "help/guide.html", {"rendered": rendered})
