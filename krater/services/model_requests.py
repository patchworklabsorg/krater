"""A team has Krater fetch a model from Hugging Face before any job names it (docs/compute/models.md), so that its
first job doesn't wait for the download. Krater's storage gets it, not a machine.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import model_fetch
from krater.models import ModelRequest, Project, StoredModel
from krater.models.stored_model import MODEL_FAILED, MODEL_PENDING, MODEL_READY, MODEL_REMOVED
from krater.services import clearance, compute_jobs, funding_holds, job_models
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore
from krater.weave import WeaveClient

#: How many a project may have on their way: one model comes at a time, for all projects.
MOST = 3
#: How long the page lists one.
SHOWN = timedelta(days=30)


def may(actor: Actor, project: Project) -> bool:
    return actor.is_admin or compute_jobs.can_launch_for(actor, project)


def request(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    name: str,
    store: ObjectStore,
    weave_client: WeaveClient,
    now: datetime,
) -> ModelRequest:
    """Ask for the model `name`. Its team may, and admins, whenever the project could queue a job. Asking again starts
    the time that it counts for anew, and tries one that failed again. The caller commits."""
    if not may(actor, project):
        raise NotAllowed("Only the project's team or an admin can have Krater fetch models.")
    if project.status not in LAUNCHABLE_STATUSES:
        raise InvalidState(f"A {project.status.value} project can't run jobs, so Krater fetches no models for it.")
    funding_holds.require_not_held(project)
    clearance.require_team_cleared(session, weave_client, project)
    name = job_models.clean(name)
    if not name:
        raise ValidationFailed({"model": "Give a model on Hugging Face as owner/name, such as Qwen/Qwen3-8B."})
    model = job_models.from_hub(session, name, store, now=now)
    # Two requests at once must not both be the last that is allowed.
    session.execute(sa.select(Project.id).where(Project.id == project.id).with_for_update())
    asked = sa.select(ModelRequest).where(ModelRequest.project_id == project.id)
    found = session.scalars(asked.where(ModelRequest.model_id == model.id)).one_or_none()
    others = session.scalar(
        sa.select(sa.func.count())
        .select_from(ModelRequest)
        .join(StoredModel, StoredModel.id == ModelRequest.model_id)
        .where(
            ModelRequest.project_id == project.id,
            ModelRequest.model_id != model.id,
            StoredModel.state == MODEL_PENDING,
            model_fetch.is_asked(now),
        )
    )
    if not model.ready and others >= MOST:
        raise ValidationFailed(
            {"model": f"Krater already fetches {others} models for this project. Wait for one, or cancel one."}
        )
    if found is None:
        found = ModelRequest(project_id=project.id, model_id=model.id)
        found.model = model
        session.add(found)
    found.name, found.requested_by_id, found.requested_at, found.cancelled_at = name, actor.user.id, now, None
    session.flush()
    return found


def cancel(session: Session, actor: Actor, *, project: Project, request_id: uuid.UUID, now: datetime) -> ModelRequest:
    """Take one back. A download that no job and no other project waits for ends; a stored model stays."""
    if not may(actor, project):
        raise NotAllowed("Only the project's team or an admin can cancel this.")
    found = session.get(ModelRequest, request_id)
    if found is None or found.project_id != project.id or found.cancelled_at is not None:
        raise NotFound("No such model.")
    found.cancelled_at = now
    session.flush()
    return found


def listed(session: Session, project: Project, *, now: datetime) -> list[dict[str, Any]]:
    """What the project asked for, newest first, for its page and the API."""
    rows = session.scalars(
        sa.select(ModelRequest)
        .where(
            ModelRequest.project_id == project.id,
            ModelRequest.cancelled_at.is_(None),
            ModelRequest.requested_at >= now - SHOWN,
        )
        .order_by(ModelRequest.requested_at.desc())
    )
    return [shown(row, now=now) for row in rows]


def shown(row: ModelRequest, *, now: datetime) -> dict[str, Any]:
    """One, with its state: `waiting`, `fetching`, `ready`, `failed`, or `gone` when a job has to have it fetched
    again. `note` says more, if there is more to say."""
    model, state, note = row.model, "waiting", None
    if model.state == MODEL_READY:
        state = "ready"
    elif model.state == MODEL_FAILED:
        state, note = "failed", model.error
    elif model.state == MODEL_REMOVED:
        state, note = "gone", "It made room for other models. Ask again, or name it in a job, and Krater fetches it."
    elif row.requested_at < now - model_fetch.ASKED_FOR:
        state, note = "gone", f"It didn't come within {model_fetch.ASKED_FOR.days} days. Ask again if you need it."
    elif model.error:
        note = f"{model.error} Krater tries again soon."
    elif model.fetched_bytes:
        state = "fetching"
    else:
        note = "One model comes at a time, and those that jobs wait for come first."
    return {
        "id": str(row.id),
        "name": row.name,
        "state": state,
        "note": note,
        "fetched_bytes": model.fetched_bytes,
        "total_bytes": model.total_bytes,
        "requested_at": row.requested_at,
    }


__all__ = ["cancel", "listed", "may", "request", "shown"]
