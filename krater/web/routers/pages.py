"""Publicly reachable pages: the home page and the health check."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from krater import signing_keys
from krater.config import get_settings
from krater.db import get_session
from krater.models import Project, ProjectStatus, RevisionKind, RevisionOutcome, User
from krater.services import (
    definition_files,
    funding_holds,
    grants,
    network_watch,
    ops_alerts,
    ospool_grants,
    past_projects,
    people,
    teams,
)
from krater.services import projects as project_service
from krater.services import users as user_service
from krater.weave import WeaveClient, get_weave_client
from krater.web.deps import current_user
from krater.web.templates import templates

router = APIRouter()


@router.get("/projects")
def projects() -> RedirectResponse:
    """A project's address without its end. The home page lists the member's projects."""
    return RedirectResponse("/", status_code=303)


@router.get("/", response_class=HTMLResponse)
def home(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    user: Annotated[User | None, Depends(current_user)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
) -> HTMLResponse:
    if user is None:
        return templates.TemplateResponse(request, "home.html", {"signed_in": False})

    # Display/navigation only (which links to show, and a rough count) -- every action those links
    # lead to re-checks Weave via `fresh_actor` before it does anything.
    actor = user_service.cached_actor(user)
    my_projects = project_service.list_projects_for_user(db_session, user_id=user.id)
    invitations = teams.pending_invitations(db_session, user.id)
    leads = people.names(weave_client, [invitation.project.submitter for invitation in invitations])
    # Everything that `/reviews` lists.
    review_queue_count = (
        len(project_service.review_queue(db_session, actor)) + len(definition_files.pending_for(db_session, actor))
        if actor.is_reviewer
        else 0
    )
    held = grants.held_project_ids(db_session, [project.id for project in my_projects])
    ospool = ospool_grants.project_ids_with_grants(db_session, [project.id for project in my_projects])

    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "signed_in": True,
            "my_projects": my_projects,
            "holds": {
                project.id: label
                for project in my_projects
                if (
                    label := funding_holds.approval_label(
                        project,
                        verification_held=project.id in held,
                        ospool=project.id in ospool,
                        ospool_named=ospool_grants.names_ospool(actor, project),
                    )
                )
            },
            "next_steps": {project.id: _next_step(project) for project in my_projects},
            "invitations": [(invitation, leads[invitation.project.submitter_id]) for invitation in invitations],
            "is_reviewer": actor.is_reviewer,
            "is_admin": actor.is_admin,
            "review_queue_count": review_queue_count,
            # An admin's way there is the admin page.
            "past_invited": not actor.is_admin and past_projects.is_invited(db_session, actor),
        },
    )


@router.get("/robots.txt", response_class=PlainTextResponse)
def robots() -> str:
    """Search engines may read the public pages: the gallery, prices and help. The rest needs a sign-in anyway."""
    private = ("/projects/", "/admin", "/reviews", "/account/", "/api/")
    return "User-agent: *\n" + "".join(f"Disallow: {path}\n" for path in private)


@router.get("/favicon.ico", include_in_schema=False)
def favicon() -> RedirectResponse:
    """Browsers and link previews ask for this path whatever the page's `<link rel="icon">` says."""
    return RedirectResponse("/static/icon.svg", status_code=301)


_NEXT_STEPS = {
    ProjectStatus.DRAFT: "Not submitted yet: it goes to reviewers once you submit it.",
    ProjectStatus.PENDING_REVIEW: "With the reviewers. They ask questions in the project's Slack channel.",
    ProjectStatus.CHANGES_REQUESTED: "A reviewer asked for changes: open it to read why, then submit it again.",
    ProjectStatus.APPROVED: "Approved: open it to run jobs and post updates.",
    ProjectStatus.PENDING_COMPLETION_REVIEW: "Reviewers are reading your write-up.",
    ProjectStatus.COMPLETION_CHANGES_REQUESTED: "A reviewer asked for changes to your write-up: open it to read why.",
}


def _next_step(project: Project) -> str | None:
    """One line under a project in the home list: whose turn it is. The project page says it in full."""
    current = project.current_revision
    if project.status is ProjectStatus.APPROVED and current is not None:
        name = "completion" if current.kind is RevisionKind.COMPLETION else "amendment"
        if current.submitted_at is None:
            return f"You have an unfinished {name} draft: open it to finish or discard it."
        if current.kind is RevisionKind.AMENDMENT and current.outcome is RevisionOutcome.PENDING:
            return f"Your {'top-up request' if current.topup else 'amendment'} is with the reviewers."
    if project.status is ProjectStatus.APPROVED and project.funding_hold is not None:
        return "Approved, but its budget and compute wait until an admin clears the hold."
    return _NEXT_STEPS.get(project.status)


@router.get("/image-signing-keys")
def image_signing_keys() -> PlainTextResponse:
    """The public keys that Krater's image signatures count with, the one it signs with now first. Open: whoever has an
    archived SIF checks it with them (docs/compute/images.md "Checking an archived SIF"). Each PEM block is one file for
    `apptainer verify --key`."""
    keys = get_settings().compute_image_signing_keys
    said = [f"# {signing_keys.key_id(each)}\n{signing_keys.pem(each)}" for each in keys]
    return PlainTextResponse("\n".join(said) or "# Krater signs no images here.\n")


@router.get("/healthz")
def healthz(session: Annotated[Session, Depends(get_session)]) -> dict[str, str]:
    """200 once the database answers, with the commit this image was built from (`KRATER_REVISION`, set by CI's
    image build), so `curl <site>/healthz` says which commit is live. Open: a commit id is public in the repo."""
    session.execute(text("SELECT 1"))
    revision = os.environ.get("KRATER_REVISION", "").strip()
    return {"status": "ok", **({"revision": revision} if revision else {})}


@router.get("/healthz/edge")
def healthz_edge(session: Annotated[Session, Depends(get_session)]):
    """alastor, the public edge, requests this every minute over the path runners report on (Cloudflare, alastor,
    the tailnet to weft): while it arrives, runners can reach Krater. The scheduler holds actions on silent runners
    when it stops (`krater.services.network_watch`). Open, like `/healthz`: a forged request can only make Krater act
    as it did before the check existed."""
    if network_watch.record_edge_ping(session, now=datetime.now(UTC)):
        session.commit()
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


@router.get("/healthz/worker")
def healthz_worker(session: Annotated[Session, Depends(get_session)]):
    """For an uptime check outside Krater: 503 once the worker's heartbeat is stale. The worker posts every other
    admin alert itself (`krater.services.ops_alerts`), but it can't report its own death."""
    alive, last = ops_alerts.worker_alive(session, now=datetime.now(UTC))
    body = {"status": "ok" if alive else "stale", "last_heartbeat": last.isoformat() if last else None}
    return JSONResponse(body, status_code=200 if alive else 503)
