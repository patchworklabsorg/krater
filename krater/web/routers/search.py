"""`GET /search.json`: live results for the shared ⌘K command bar (needle).

Krater answers for its own records only, as the signed-in person, through the same rule its project
pages use (`teams.has_conflict`, reviewer, admin). It holds no policy of its own and no credential: the
bar in Weave, Quilt, Stash or Selvage fetches this with `credentials: "include"`, the apps are different
origins on the same site, so the browser sends Krater's session cookie and the person is simply
themselves here.

Two rules, and both are easy to break by accident:

  1. **Never redirect.** Cross-origin a redirect is opaque: the bar cannot read where it went, so it
     cannot tell "sign in" from "you may not" and reports that Krater did not answer. `require_user`
     answers 303 to `/login`, which is right for a page and wrong here, so this route depends on
     `current_user` and answers 401 itself.
  2. **The CORS headers must be on the refusal too**, or a 401 arrives unreadable and reads as "did not
     answer". Every answer this route returns carries them, the 401, the empty list and the 503
     included. A failure raised before the route cannot: a 400 from the app's validation handler and a
     500 reach the bar with no headers, and it reads both as "Krater did not answer", which is the
     right reading of either.

See patchworklabsorg/needle, docs/PROTOCOL.md.
"""

from __future__ import annotations

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from krater.config import Settings, get_settings
from krater.db import get_session
from krater.models import Project, ProjectRevision, User
from krater.services import teams
from krater.services import users as user_service
from krater.services.actor import Actor
from krater.services.errors import NotAMember
from krater.weave import WeaveClient, WeaveUnavailableError, get_weave_client
from krater.web import command_bar
from krater.web.deps import current_user

router = APIRouter()

#: Rows per type. The bar shows a handful per app; more is noise and a slower keystroke.
LIMIT = 5

#: Under this, every query matches too much to be useful.
MIN_QUERY = 2


def _cors(response: Response, request: Request, settings: Settings) -> None:
    """Allow a peer Patchwork app to read this answer. Set before anything can fail, so a refusal carries
    the headers too."""
    # Vary on Origin whatever the answer, or a cache may serve one app's headers to another.
    response.headers["Vary"] = "Origin"
    # Every row here is this person's. `Vary: Origin` says nothing about who is signed in, so a cache
    # in front of Krater that keys on the URL would serve one person's rows to the next.
    response.headers["Cache-Control"] = "no-store"
    origin = request.headers.get("origin")
    if command_bar.allowed_origin(settings, origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"


@router.options("/search.json")
def search_preflight(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """A GET with only `Accept` sends no preflight today. Answering one costs nothing and means a later
    header does not break the bar silently."""
    response = Response(status_code=204)
    _cors(response, request, settings)
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Accept"
    response.headers["Access-Control-Max-Age"] = "600"
    return response


@router.get("/search.json")
def search(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    user: Annotated[User | None, Depends(current_user)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    settings: Annotated[Settings, Depends(get_settings)],
    q: Annotated[str, Query()] = "",
) -> Response:
    """The rows for `q`: a flat list of `{type, label, hint, path}`, the Patchwork command bar shape."""
    if user is None:
        # A fact about the browser, not about the person or about any record. The bar turns it into
        # "Sign in to Krater to search it".
        return _answer(JSONResponse({"error": "not signed in"}, status_code=401), request, settings)

    try:
        # A GET, so this may reuse the directory client's short cache (see krater.web.deps).
        actor = user_service.authorize(db_session, weave_client, user, fresh=False)
    except NotAMember:
        # Signed in to Krater, but Weave no longer lists them as a Ganymede member. An empty list, not an
        # error: it reads exactly like "nothing matched", so neither the bar nor the person can tell
        # "you may not search Krater" from "there was nothing", which is the point. Saying which is
        # itself a fact about this person's standing, and the bar would ask on every keystroke.
        return _answer(JSONResponse([]), request, settings)
    except WeaveUnavailableError:
        # Fail closed, and say so: the bar shows one "Krater did not answer" line and the rest keeps working.
        return _answer(JSONResponse({"error": "Weave is unavailable"}, status_code=503), request, settings)

    query = q.strip()
    rows = _projects(db_session, actor, query) if len(query) >= MIN_QUERY else []
    return _answer(JSONResponse(rows), request, settings)


def _answer(response: Response, request: Request, settings: Settings) -> Response:
    _cors(response, request, settings)
    return response


def _projects(db_session: Session, actor: Actor, query: str) -> list[dict]:
    """The projects `actor` may open whose title matches `query`.

    The rule starts from the one `/projects/{id}` uses (`krater.web.routers.projects._can_view`): a
    reviewer or an admin may open any project; anyone else may open the ones they lead or are invited to
    (`teams.conflict_clause`, the SQL form of `teams.has_conflict`). The narrowing is in the query, so a
    row can never be wider than the page it links to, and the limit applies after it: a member whose
    match is their tenth project still sees it.

    A list is narrower than a page, though, and this is a list. A reviewer may open any project by its
    id, but the one page that lists what a team has not submitted, `/admin/drafts`, is admins only, and
    `/reviews` holds submitted revisions alone. So a reviewer who is not an admin finds another team's
    project only once it has been submitted: without that, two characters here would list the titles of
    every team's unfinished proposal, which no page of theirs does.
    """
    pattern = f"%{_escape_like(query)}%"
    stmt = sa.select(Project).where(Project.title.ilike(pattern, escape="\\"))
    mine = teams.conflict_clause(actor.user.id)
    if actor.is_admin:
        pass
    elif actor.is_reviewer:
        stmt = stmt.where(sa.or_(mine, _was_submitted()))
    else:
        stmt = stmt.where(mine)
    stmt = stmt.order_by(Project.created_at.desc()).limit(LIMIT)

    return [
        {
            "type": "project",
            "label": project.title,
            "hint": project.status.value.replace("_", " "),
            "path": f"/projects/{project.id}",
        }
        for project in db_session.scalars(stmt)
    ]


def _was_submitted() -> sa.ColumnElement[bool]:
    """True for a project that has been put up for review at least once.

    Not `status != DRAFT`. A project can be withdrawn from any state that is not terminal
    (`krater.services.projects.withdraw`), so a proposal that was never submitted and then withdrawn
    sits in `withdrawn`, which that test lets through, although no reviewer was ever asked to look at
    it. The revisions are the record of being asked.
    """
    return sa.exists().where(
        ProjectRevision.project_id == Project.id,
        ProjectRevision.submitted_at.is_not(None),
    )


def _escape_like(value: str) -> str:
    """`%` and `_` are wildcards in ILIKE. A person searching for `a_b` means those three characters."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


__all__ = ["router"]
