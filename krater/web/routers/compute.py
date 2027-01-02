"""Krater Compute for members: a project's jobs and boxes, the submit form, one job's page, and the GPU price history.

Only with `KRATER_COMPUTE_MODE=vast`; otherwise these pages don't exist. The portal never talks to Vast: it writes
jobs and requests, and the worker's scheduler acts on them.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated
from urllib.parse import quote as url_quote

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import clusters, image_scan, job_shell, model_fetch, moves, preparing, save_rhythm, sif_upload
from krater.compute import metrics as compute_metrics
from krater.config import Settings, get_settings
from krater.db import get_session
from krater.models import (
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeOutbid,
    Project,
)
from krater.models.compute_job import FINISHED_JOB_STATES, one_row_each
from krater.models.compute_move import MOVE_SWITCHING
from krater.models.sif_upload import OPEN_SIF_STATES
from krater.providers import gpus as gpu_catalog
from krater.providers.money import microusd_to_usd, usd_to_microusd
from krater.registry import Registry, RegistryError, get_registry, parse_reference
from krater.services import (
    box_access,
    boxes,
    budget,
    clearance,
    code_folders,
    compute_files,
    compute_inputs,
    compute_jobs,
    compute_settings,
    definition_files,
    job_copies,
    job_costs,
    job_files,
    job_moves,
    live_prices,
    machine_fit,
    model_requests,
    partner_usage,
    people,
    price_history,
    project_files,
    project_secrets,
    provider_settings,
    queue_priority,
    result_archive,
    smoke,
    ssh_keys,
    sweeps,
    teams,
    workspaces,
)
from krater.services import projects as project_service
from krater.services import starter as starter_job
from krater.services.actor import Actor
from krater.services.compute_jobs import JobSpec
from krater.services.errors import (
    ConfirmationRequired,
    InvalidState,
    NotAllowed,
    NotFound,
    TooFewMachines,
    ValidationFailed,
)
from krater.services.launch_rules import LAUNCHABLE_STATUSES, hourly_cap_cents
from krater.storage import StorageError, get_compute_store
from krater.weave import WeaveClient, get_weave_client
from krater.weave import links as weave_links
from krater.web import live_quote
from krater.web.charts import PricePoint, metric_chart_svg, price_chart_svg
from krater.web.csrf import verify_csrf_token
from krater.web.deps import fresh_actor, session_actor
from krater.web.flash import flash
from krater.web.forms import PostedForm
from krater.web.money import InvalidDollarAmount, parse_dollars
from krater.web.routers import inputs as input_pages
from krater.web.routers import sifs
from krater.web.templates import templates
from krater.web.textfmt import format_size
from krater.worker.app import after_copy, after_override, kick_compute, kick_model_fetch

#: A job, or a cluster, in one of these states changes no more: its page needn't update itself.
OVER = frozenset(state.value for state in FINISHED_JOB_STATES)

router = APIRouter()

ESCALATION_LABELS = {
    ComputeEscalation.KEEP_WAITING: "Keep waiting",
    ComputeEscalation.RAISE_BID: "Accept offers up to my max price",
    ComputeEscalation.ON_DEMAND: "Rent on demand, up to my max price",
    ComputeEscalation.CANCEL: "Cancel the job",
}


def _require_compute() -> None:
    if not get_settings().compute_on:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


def _is_team(actor: Actor, project: Project) -> bool:
    return teams.on_team(project, actor.user.id)


def _project(session: Session, actor: Actor, project_id: uuid.UUID) -> Project:
    project = project_service.get_project(session, project_id=project_id)
    if not (_is_team(actor, project) or actor.is_reviewer or actor.is_admin):
        raise NotFound(f"No project with id {project_id}.")
    return project


def _pinned_reference(image: str, digest: str | None) -> str | None:
    """`image` at exactly `digest`, for the admin's Inspect button; None without a digest."""
    if digest is None:
        return None
    try:
        return parse_reference(image).pinned(digest)
    except (RegistryError, ValueError):
        return None


def _job(session: Session, project: Project, job_id: uuid.UUID) -> ComputeJob:
    job = session.get(ComputeJob, job_id)
    if job is None or job.project_id != project.id:
        raise NotFound("No such job.")
    return job


def _starter_posted(folder: str) -> dict:
    """The new-job form, filled in for the starter job (`examples/starter`, the same as `krater init`'s job.toml)."""
    return {
        "kind": "job",
        "name": "starter",
        "image": compute_jobs.DEFAULT_IMAGE,
        "command": f'cd "$KRATER_INPUT_DIR/{folder.rstrip("/")}" && python train.py --minutes 20',
        "gpu": ["RTX 3060", "RTX 4060 Ti", "RTX 3090"],
        "order": "limit",
        "limit": "0.15",
        "max_runtime_minutes": "45",
        "checkpoint_upload_minutes": "5",
        "inputs": folder,
        "interruptible": "on",
        "data_out_gb": "1",
        "smoke": "on",
    }


def _checkpoint_freshness(
    files: list[compute_files.JobFile], job: ComputeJob, *, now: datetime, gap_minutes: float | None = None
) -> dict | None:
    """For a running job's page: when a checkpoint last reached storage, and whether that's overdue (what a move
    would lose). Overdue: running longer than twice the upload interval (and 5 minutes for the first upload) with
    nothing stored, or the newest stored more than twice the interval and the job's own usual gap between saves ago
    (`gap_minutes`, `krater.compute.save_rhythm`). Counted from the command's start, so never overdue while the job
    still gets its files. None for a box or a job not running."""
    if job.kind is not ComputeJobKind.JOB or job.state is not ComputeJobState.RUNNING:
        return None
    live = [row for row in getattr(job, "instances", None) or () if getattr(row, "is_live", False)]
    running_since = (preparing.command_since(job) or now) if live else None
    return compute_files.checkpoint_freshness(
        files,
        every_minutes=job.checkpoint_upload_minutes or compute_jobs.DEFAULT_CHECKPOINT_UPLOAD_MINUTES,
        running_since=running_since or job.started_at,
        now=now,
        gap_minutes=gap_minutes,
    )


def _move_context(
    session: Session,
    actor: Actor,
    job: ComputeJob,
    files: list[compute_files.JobFile] | None,
    *,
    now: datetime,
    gap_minutes: float | None = None,
) -> dict:
    """The job page's "Move to another machine": whether it is there, and what to say before."""
    may = job.is_active and job_moves.may_move(actor, job)
    moving = moves.of_job(session, job.id) if may else None
    can_move = may and moving is None and job_moves.why_not(job) is None
    return {
        "moving": moving,
        "can_stay": moving is not None and moving.state != MOVE_SWITCHING,
        "can_move": can_move,
        "move_loss": job_moves.loss(job, files, now=now, gap_minutes=gap_minutes) if can_move else None,
        "move_outputs_note": job_moves.OUTPUTS_NOTE,
        # Admins only: a member never sees a partner's machines.
        "move_machines": job_moves.machines(session, job) if can_move and actor.is_admin else [],
    }


def _can_go_on(job: ComputeJob, files: list[compute_files.JobFile]) -> bool:
    """Whether a new job can start from this one's checkpoints (`compute_inputs.start_from`)."""
    ended = job.kind is ComputeJobKind.JOB and job.cluster_id is None and job.state in FINISHED_JOB_STATES
    return ended and (bool(job.checkpoint_sources) or any(file.area == "checkpoints" for file in files))


def _spend_cap(raw: str) -> int:
    """The form's "Stop once it has cost ($)": dollars, to cents."""
    try:
        return parse_dollars(raw)
    except InvalidDollarAmount:
        raise ValidationFailed({"max_spend": "Give the spend cap in dollars, such as 5 or 12.50."}) from None


def _rate(raw: str, field: str) -> int:
    try:
        value = Decimal(raw.strip().lstrip("$"))
    except InvalidOperation:
        raise ValidationFailed({field: "Enter a price in dollars per hour, such as 0.12."}) from None
    if not value.is_finite() or not Decimal(0) < value <= Decimal(1000):  # "nan" is a Decimal, and can't be compared
        raise ValidationFailed({field: "Enter a price above zero, in dollars per hour."})
    return usd_to_microusd(value)


def _workspace_fields(posted: dict, kind: ComputeJobKind) -> dict:
    """A box's workspace choice from the form: continue a workspace (its id), or start a new one with a name."""
    if kind is not ComputeJobKind.BOX:
        return {}
    chosen = posted.get("workspace", "new").strip()
    if chosen in ("", "new"):
        return {"workspace_name": posted.get("workspace_name", "").strip() or None}
    try:
        workspace_id = uuid.UUID(chosen)
    except ValueError:
        raise ValidationFailed({"workspace": "Choose a workspace from the list."}) from None
    return {"workspace_id": workspace_id, "end_holder": posted.get("end_holder") == "on"}


def _chosen_id(posted: dict, field: str, what: str) -> uuid.UUID | None:
    chosen = posted.get(field, "").strip()
    try:
        return uuid.UUID(chosen) if chosen else None
    except ValueError:
        raise ValidationFailed({field: f"Choose {what} from the list."}) from None


def _int(raw: str, field: str, label: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ValidationFailed({field: f"Enter a whole number for {label}."}) from None


@router.get("/projects/{project_id}/compute")
def compute_index(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
    show: str = "",
):
    _require_compute()
    project = _project(db_session, actor, project_id)
    return _index_page(request, db_session, actor, project, only_active=show == "active")


def _index_page(
    request: Request,
    db_session: Session,
    actor: Actor,
    project: Project,
    *,
    errors=None,
    posted=None,
    only_active: bool = False,
):
    jobs = list(
        db_session.scalars(
            sa.select(ComputeJob)
            .where(ComputeJob.project_id == project.id, one_row_each())
            .order_by(ComputeJob.created_at.desc(), ComputeJob.queued_at.desc())  # a sweep's jobs share the first
        )
    )
    wishes = model_requests.listed(db_session, project, now=datetime.now(UTC))
    return templates.TemplateResponse(
        request,
        "compute/index.html",
        {
            "project": project,
            "jobs": [job for job in jobs if job.whole.state.value not in OVER] if only_active else jobs,
            "all_jobs": len(jobs),
            "only_active": only_active,
            "money": _budget_left(db_session, project),
            "fixed_price": {
                name
                for name in {job.provider for job in jobs}
                if provider_settings.machine_rate(db_session, name) is not None
            },
            "definitions_on": definition_files.enabled(),
            "sifs_shown": sifs.shown(db_session, project),
            # Not after a form with errors: its address is no page to load again.
            "is_live": not errors
            and (
                any(job.whole.state.value not in OVER for job in jobs)
                or any(wish["state"] in ("waiting", "fetching") for wish in wishes)
            ),
            "models": wishes,
            "can_fetch_models": model_requests.may(actor, project)
            and project.status in LAUNCHABLE_STATUSES
            and project.funding_hold is None
            and model_fetch.limit_bytes(get_settings()) > 0,
            "can_launch": _is_team(actor, project)
            and project.status in LAUNCHABLE_STATUSES
            and project.funding_hold is None,  # held: launching is refused (`funding_holds`)
            "secrets": project_secrets.list_secrets(db_session, project),
            "secrets_enabled": project_secrets.enabled(get_settings()),
            "can_manage_secrets": actor.is_member and (_is_team(actor, project) or actor.is_admin),
            "max_secrets": project_secrets.MAX_SECRETS_PER_PROJECT,
            "inputs": _inputs_or_none(project),
            "can_change_inputs": input_pages.can_change(actor, project),
            "can_see_files": compute_files.can_read(actor, project),
            "errors": errors or {},
            "posted": posted or {},
        },
        status_code=422 if errors else 200,
    )


def _budget_left(session: Session, project: Project) -> dict[str, int] | None:
    """What is left of the project's budget, and how much of it its active jobs may still use. A job that needs more
    than the rest waits in the queue, so the pages where jobs are made say it. `None` for a project without a budget."""
    if budget.ceiling_cents(session, project) <= 0:
        return None
    left = budget.remaining_cents(session, project)
    held = compute_jobs.held_cents(session, project.id)
    return {"left_cents": left, "held_cents": held, "free_cents": max(left - held, 0)}


def _inputs_or_none(project: Project) -> list[compute_inputs.Row] | None:
    """The project's inputs, folders in one line each, or None when storage didn't answer (the page still renders)."""
    try:
        return compute_inputs.in_folder(compute_inputs.list_inputs(get_compute_store(), project.id))
    except StorageError:
        return None


@router.post("/projects/{project_id}/compute/models", dependencies=[Depends(verify_csrf_token)])
def fetch_model(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    model: Annotated[str, Form()] = "",
):
    """Have Krater fetch a model before any job names it (`krater.services.model_requests`)."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    try:
        wish = model_requests.request(
            db_session,
            actor,
            project=project,
            name=model,
            store=get_compute_store(),
            weave_client=weave_client,
            now=datetime.now(UTC),
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _index_page(request, db_session, actor, project, errors=exc.errors, posted={"model": model})
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse(f"/projects/{project.id}/compute", status_code=303)
    name, ready = wish.name, wish.model.ready
    db_session.commit()
    if not ready:
        kick_model_fetch()
    said = f"Krater has {name} already." if ready else f"Krater fetches {name}. This page shows how far it is."
    flash(request, said, "success")
    return RedirectResponse(f"/projects/{project.id}/compute#models", status_code=303)


@router.post("/projects/{project_id}/compute/models/{request_id}/cancel", dependencies=[Depends(verify_csrf_token)])
def cancel_model(
    request: Request,
    project_id: uuid.UUID,
    request_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    _require_compute()
    project = _project(db_session, actor, project_id)
    wish = model_requests.cancel(db_session, actor, project=project, request_id=request_id, now=datetime.now(UTC))
    db_session.commit()
    flash(request, f"{wish.name} is off the list. A download that a job waits for goes on.", "success")
    return RedirectResponse(f"/projects/{project.id}/compute#models", status_code=303)


@router.post("/projects/{project_id}/compute/secrets", dependencies=[Depends(verify_csrf_token)])
def set_secret(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    name: Annotated[str, Form()] = "",
    value: Annotated[str, Form()] = "",
    value_lines: Annotated[str, Form()] = "",
):
    _require_compute()
    project = _project(db_session, actor, project_id)
    # A browser sends the lines of a text field with CRLF, which a key file on a machine can't have.
    value = value or value_lines.replace("\r\n", "\n")
    try:
        secret = project_secrets.set_secret(
            db_session, actor, project=project, name=name, value=value, settings=get_settings()
        )
    except ValidationFailed as exc:
        db_session.rollback()
        # Never echo the value back into the page.
        return _index_page(request, db_session, actor, project, errors=exc.errors, posted={"name": name})
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse(f"/projects/{project.id}/compute", status_code=303)
    db_session.commit()
    flash(request, f"Saved {secret.name}. Jobs get it when they next start.", "success")
    return RedirectResponse(f"/projects/{project.id}/compute", status_code=303)


@router.post("/projects/{project_id}/compute/secrets/{name}/delete", dependencies=[Depends(verify_csrf_token)])
def delete_secret(
    request: Request,
    project_id: uuid.UUID,
    name: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    _require_compute()
    project = _project(db_session, actor, project_id)
    project_secrets.delete_secret(db_session, actor, project=project, name=name)
    db_session.commit()
    flash(request, f"Deleted {name}. Running machines keep the value they started with.", "success")
    return RedirectResponse(f"/projects/{project.id}/compute", status_code=303)


def _form_page(
    request: Request,
    db_session: Session,
    project: Project,
    weave_client: WeaveClient,
    *,
    errors=None,
    posted=None,
    status_code=200,
    transfer_warning: str | None = None,
    fit: machine_fit.Fit | None = None,
    fit_ask: machine_fit.Fit | None = None,
    fit_names: bool = False,
    estimate=None,
    source: ComputeJob | None = None,
    quote: dict | None = None,
    live_table: dict | None = None,
    starter: bool = False,
    image_warnings: list[str] | None = None,
    estimate_jobs: int = 1,
    job_file: dict | None = None,
):
    settings = get_settings()
    policy = compute_settings.effective_policy(db_session, project)
    latest = price_history.latest(db_session)
    held = workspaces.holders(db_session, project)
    workspace_choices = [
        {
            "id": ws.id,
            "name": ws.name,
            "last_saved_at": ws.last_saved_at,
            "files": ws.files,
            "bytes": ws.bytes,
            "holder": held.get(ws.id),
            "stop_saved": workspaces.last_stop_saved(held[ws.id]) if ws.id in held else True,
        }
        for ws in workspaces.list_workspaces(db_session, project)
    ]
    # The newest sample's time: the table is Krater's hourly check, not live prices, and says so.
    sampled_at = max((sample.sampled_at for sample in latest), default=None)
    age_minutes = None if sampled_at is None else max(0, int((datetime.now(UTC) - sampled_at).total_seconds() // 60))
    choices = provider_settings.choices(db_session, weave_client, project)
    usable = [choice for choice in choices if choice.refused is None]
    shapes = {choice.name: _provider_shape(db_session, choice, settings) for choice in usable}
    # "Run again" on a provider the project can't use any more: the member must choose, not get the only other one.
    wanted = (posted or {}).get("provider")
    lost = next((choice for choice in choices if choice.name == wanted and choice.refused is not None), None)
    return templates.TemplateResponse(
        request,
        "compute/new.html",
        {
            "project": project,
            "money": _budget_left(db_session, project),
            "gpus": _form_gpus(settings, shapes),
            "latest": latest,
            "prices_sampled_at": sampled_at,
            "prices_age_minutes": age_minutes,
            "cap_cents": hourly_cap_cents(project, settings),
            "transfer_cap_per_tb": compute_settings.format_value(
                compute_settings.FIELDS_BY_NAME["transfer_cap_microusd_per_gb"], policy.transfer_cap_microusd_per_gb
            ),
            "transfer_warning": transfer_warning,
            "fit": fit,
            "fit_ask": fit_ask,
            "fit_names": fit_names,
            "estimate": estimate,
            "quote": quote,
            "live_table": live_table,
            "source": source,
            "starter": starter,
            "job_file": job_file,
            # It runs a public image at a price of a few cents, which only a marketplace of cheap machines has.
            "starter_fits": any({"image", "bids"} <= set(shape["has"]) for shape in shapes.values()),
            "image_warnings": image_warnings or [],
            "escalations": ESCALATION_LABELS,
            "errors": errors or {},
            "posted": posted or {},
            "default_image": compute_jobs.DEFAULT_IMAGE,
            # Offered only when there is one to choose: an approved, built version of the team's own file.
            "definitions": definition_files.runnable(db_session, project) if definition_files.enabled() else [],
            **_sif_choices(db_session, project),
            "sif_kept": _sif_kept(db_session, project, (posted or {}).get("sif", "")),
            "smoke_minutes": smoke.DEFAULT_SMOKE_MINUTES,
            "smoke_max": smoke.MAX_SMOKE_MINUTES,
            "max_sweep_jobs": sweeps.MAX_JOBS,
            **input_pages.upload_widget(project),  # for the folder of code
            "estimate_jobs": estimate_jobs,
            "checkpoint_upload_default": compute_jobs.DEFAULT_CHECKPOINT_UPLOAD_MINUTES,
            "checkpoint_upload_max": compute_jobs.MAX_CHECKPOINT_UPLOAD_MINUTES,
            "workspaces": workspace_choices,
            "has_ssh_key": bool(ssh_keys.authorized_keys_for(db_session, request.state.nav_user.id)),
            # Compute is held until Weave clears every team member (`krater.services.clearance`); the page says who
            # first, and the submit checks Weave fresh. `None`: Weave couldn't say right now.
            **_verification(db_session, weave_client, project),
            "weave_verification_url": weave_links.verification_url(),
            # Where the job runs, asked only when there is something to choose. A provider the project may not use isn't
            # shown at all.
            "provider_choices": usable if len(usable) > 1 or lost is not None else [],
            "provider_lost": lost,
            "nowhere": None if usable else provider_settings.NOWHERE,
            # What each of them can do, for the form to show only the fields that count (static/js/compute-form.js).
            "provider_shapes": shapes,
            "provider_facts": [shape for shape in shapes.values() if shape["fixed"]],
            "clusters": [
                (name, shape["most_machines"]) for name, shape in shapes.items() if shape["most_machines"] > 1
            ],
            "runtimes": [(name, shape["title"], shape["longest"]) for name, shape in shapes.items()],
            # CPU only, offered only when a provider the project may use has CPU-only machines: a Vast-only Krater
            # shows the form as it always did.
            "cpu_titles": [c.title for c in usable if c.info.cpu_only],
            "multiplier_notes": _multiplier_notes(db_session, project, usable),
        },
        status_code=status_code,
    )


def _multiplier_notes(session: Session, project: Project, usable: list[provider_settings.Choice]) -> list[str]:
    """For each provider the form offers that isn't at 1.00x: "Azure prices are counted at 0.2x of Azure's own price."
    A fixed price is shown as it counts, so it needs no note."""
    notes = []
    for choice in usable:
        if provider_settings.machine_rate(session, choice.name) is not None:
            continue
        note = provider_settings.multiplier_text(provider_settings.get(session, choice.name), choice.title)
        if note is not None:
            notes.append(note)
    return notes


def _provider_shape(session: Session, choice: provider_settings.Choice, settings: Settings) -> dict:
    """What the form needs to know of a provider: `has` names what a job there may use, which the form's fields ask for
    in `data-needs`, and `gpus` its GPU models (`None`: any)."""
    info, can = choice.info, choice.info.capabilities
    rate = provider_settings.machine_rate(session, choice.name)
    image = not info.runs_sif or settings.compute_image_imports
    most_machines = provider_settings.max_cluster_machines(session, choice.name) or 1
    models = None
    if choice.name == partner_usage.PROVIDER:
        models = partner_usage.gpu_models(session) or None
    elif info.gpu_names is not None:
        models = [name for name in settings.price_history_gpus if gpu_catalog.canonical(name) in info.gpu_names]
        models += sorted(info.gpu_names - {gpu_catalog.canonical(name) for name in models})
    has = {
        f"is-{choice.name}": True,
        "cluster": most_machines > 1,
        "boxes": can.boxes,
        "image": image,
        "own-software": info.runs_sif,
        "only-own-software": not image,
        "bids": can.bids,
        "price": rate is None,
        "billed-data": info.bills_data,
        "rental-choice": can.on_demand and can.interruptible,
        "on-demand": can.on_demand,
        "cpu": info.cpu_only,
        "gpu": info.gpu_names != frozenset(),
        "any-gpu": info.gpu_names is None and choice.name != partner_usage.PROVIDER,
    }
    return {
        "name": choice.name,
        "title": choice.title,
        "has": [name for name, yes in has.items() if yes],
        "gpus": models,
        "fixed": rate is not None,
        "rate": rate,
        "longest": provider_settings.max_runtime(session, choice.name),
        "most_machines": most_machines,
    }


def _left_out(posted: dict, shape: dict) -> list[str]:
    """Take out of a job file's fields what its provider can't do, and say so: the form hides those fields, so the job
    would run without them and nobody would know."""
    has, title, notes = shape["has"], shape["title"], []
    if posted["kind"] == "box" and "boxes" not in has:
        posted["kind"] = "job"
        notes.append(f"The file starts a box, and {title} has none: this is a job now.")
    if "cluster" not in has and (posted.get("machines", "1") != "1" or posted.get("commands")):
        own = " The commands for single machines are left out." if posted.get("commands") else ""
        posted.pop("machines", None)
        posted.pop("commands", None)
        notes.append(f"The file asks for several machines, and {title} runs each job on one: this job has one.{own}")
    if posted.get("machine") == "cpu" and "cpu" not in has:
        del posted["machine"]
        notes.append(f"The file asks for no GPU, and {title} has no CPU-only machines: choose a GPU.")
    elif "gpu" not in has:
        if posted.get("machine") != "cpu" and (
            posted["gpu"] or posted.get("min_vram") or posted.get("num_gpus", "1") != "1"
        ):
            notes.append(f"The file asks for GPUs, and {title} has none: this job is CPU only.")
        posted["gpu"] = []
        posted.pop("min_vram", None)
        posted.pop("num_gpus", None)
    elif shape["gpus"] is not None:
        # In the form's own spelling, which its boxes go by.
        offered = {gpu_catalog.canonical(name) or name: name for name in shape["gpus"]}
        asked = {name: offered.get(gpu_catalog.canonical(name) or name) for name in posted["gpu"]}
        posted["gpu"] = [found for found in asked.values() if found]
        if missing := [name for name, found in asked.items() if not found]:
            notes.append(f"{title} has no {', '.join(missing)}: choose another GPU.")
    for name, what in (("definition", "a definition file"), ("sif", "an uploaded SIF")):
        if posted.get(name) and "own-software" not in has:
            del posted[name]
            notes.append(f"The file runs {what}, and {title} runs only container images: give one.")
    return notes


def _form_gpus(settings: Settings, shapes: dict[str, dict]) -> list[str]:
    """The GPU models to tick: the ones Krater keeps prices of, and those of each provider with a list of its own."""
    names = list(settings.price_history_gpus)
    for shape in shapes.values():
        names += [name for name in shape["gpus"] or [] if name not in names]
    return names


def _follow_provider(session: Session, weave_client: WeaveClient, project: Project, posted: dict) -> tuple[bool, bool]:
    """Set the choices that the job's provider doesn't leave to the member, which the form's script hides. Returns
    whether its price is fixed, so that the form's price fields don't count, and whether it takes bids, so that a limit
    order can hold its machine."""
    chosen = provider_settings.resolve(session, weave_client, project, posted.get("provider") or None)
    if chosen is None:
        return False, True
    if chosen.gpu_names == frozenset():
        posted["machine"] = "cpu"
    if not chosen.capabilities.on_demand:
        posted["interruptible"] = "on"
    elif not chosen.capabilities.interruptible:
        posted.pop("interruptible", None)
    return provider_settings.machine_rate(session, chosen.name) is not None, chosen.capabilities.bids


@router.get("/projects/{project_id}/compute/new")
def new_job(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    from_job: Annotated[uuid.UUID | None, Query(alias="from")] = None,
    workspace: uuid.UUID | None = None,
    starter: bool = False,
    checkpoints: bool = False,
):
    _require_compute()
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        raise NotAllowed("Only the project's team can run jobs on its budget.")
    if starter:
        # "Try the starter job": its script goes in the project's inputs, and the form is filled in to run it.
        folder = compute_inputs.ensure_starter(get_compute_store(), actor, project=project)
        live_table = live_quote.start_table(db_session)
        return _form_page(
            request,
            db_session,
            project,
            weave_client,
            posted=_starter_posted(folder),
            live_table=live_table,
            starter=True,
        )
    source = None if from_job is None else _job(db_session, project, from_job)
    # Opening the form searches Vast again for the "Cheapest now" column, if it's stale (`live_prices.TABLE_FRESH`).
    live_table = live_quote.start_table(db_session)
    if source is None:
        # "Continue in a new box" on a workspace's page: the empty form's choices, with a box and that workspace.
        posted = None
        if workspace is not None:
            posted = {"kind": "box", "workspace": str(workspace), "order": "limit", "interruptible": "on"}
        return _form_page(request, db_session, project, weave_client, posted=posted, live_table=live_table)
    # "Run again": the same job's fields, to queue as they are or change first. Only a job of this project.
    # To go on from its checkpoints is for that job alone, and not for each job of the sweep it was the test of.
    posted = code_folders.as_posted(_posted_from(source) if checkpoints else _queued_as(db_session, source))
    if checkpoints:
        posted["checkpoints_from"] = str(source.id)
    return _form_page(request, db_session, project, weave_client, posted=posted, source=source, live_table=live_table)


def _queued_as(session: Session, job: ComputeJob) -> dict:
    """The form's fields that queued `job`: with the whole sweep, if it is a sweep's smoke test."""
    posted = _posted_from(job)
    if (whole := sweeps.kept(session, job)) is not None:
        own = [{"machine": number, "command": text} for number, text in whole["machine_commands"].items()]
        posted.update({key: str(whole[key]) for key in ("name", "command", "copies", "sweep")}, commands=own)
    return posted


@router.post("/projects/{project_id}/compute/new", dependencies=[Depends(verify_csrf_token)])
def new_job_from_file(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    job_file: Annotated[str, Form()] = "",
):
    """The form, filled in from a job file (`krater submit -f`). Queues nothing."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        raise NotAllowed("Only the project's team can run jobs on its budget.")
    shown = {"text": job_file, "error": None, "notes": []}
    posted = None
    try:
        loaded = job_files.load(db_session, project, job_file)
    except ValidationFailed as exc:
        shown["error"] = " ".join(exc.errors.values())
    else:
        posted, shown["notes"] = code_folders.as_posted(loaded.posted), loaded.notes
        wanted = posted.get("provider")
        choices = provider_settings.choices(db_session, weave_client, project)
        if wanted and wanted not in {each.name for each in choices}:
            del posted["provider"]
            shown["notes"].append(
                f"The file asks for the provider “{wanted}”, which Krater doesn't have here. Check where the job runs."
            )
        # Where it runs: as asked, or else the form's own first choice.
        usable = [each for each in choices if each.refused is None]
        runs = next((each for each in usable if each.name == posted.get("provider")), None)
        if runs is None and "provider" not in posted and usable:
            runs = usable[0]
        if runs is not None:
            shown["notes"] += _left_out(posted, _provider_shape(db_session, runs, get_settings()))
    return _form_page(
        request,
        db_session,
        project,
        weave_client,
        posted=posted,
        job_file=shown,
        live_table=live_quote.start_table(db_session),
        status_code=422 if shown["error"] else 200,
    )


@router.get("/projects/{project_id}/compute/starter.zip")
def starter_zip(
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
):
    """The starter job as a folder, as `krater init` writes it, for this project."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    return Response(
        starter_job.as_zip(project),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{starter_job.NAME}.zip"'},
    )


@router.get("/projects/{project_id}/compute/{job_id}/job.toml")
def job_as_file(
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
):
    """The job as a job file, which `krater submit -f` or the form queues again."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    return Response(
        job_files.dump(db_session, project, _queued_as(db_session, job)),
        media_type="application/toml",
        headers={"Content-Disposition": 'attachment; filename="job.toml"'},
    )


def _verification(session: Session, weave_client: WeaveClient, project: Project) -> dict:
    """The team's verification for the job form: everyone (`verification_team`) and who isn't cleared yet
    (`verification_pending`); both `None` when Weave can't be reached."""
    team = clearance.team_for_display(session, weave_client, project)
    pending = None if team is None else [member for member in team if not member.cleared]
    return {"verification_team": team, "verification_pending": pending}


def _rate_text(microusd: int) -> str:
    return format(microusd_to_usd(microusd).normalize(), "f")


def _sif_choices(db_session: Session, project: Project) -> dict:
    """The uploaded SIFs that a job can run, and whether the form takes a new one."""
    if sif_upload.why_off(db_session, project.id, get_settings()) is not None:
        return {"sifs_on": False, "sifs": []}
    ready = [each for each in sif_upload.for_project(db_session, project) if each.ready]
    return {"sifs_on": True, "sifs": ready, "sif_max_bytes": sif_upload.MAX_BYTES, "sif_select": "job-sif"}


def _sif_kept(db_session: Session, project: Project, chosen: str) -> str:
    """What the form calls a chosen file that no job can run now. Only this project's uploads have a name here."""
    if chosen == "not-uploaded":  # static/js/sif-upload.js
        return "A file that isn't uploaded"
    for each in sif_upload.for_project(db_session, project):
        if str(each.id) == chosen and each.state in OPEN_SIF_STATES:
            return f"{each.name}, not ready yet"
    return "The earlier file, which can't run now"


def _posted_from(job: ComputeJob) -> dict:
    """A job's fields as the form posts them, so the form comes back filled in."""
    command, own_commands = compute_jobs.cluster_commands(job)
    posted = {
        "name": job.whole.name,
        "kind": job.kind.value,
        "image": job.image,
        "command": command or "",
        "machines": str(job.machines),
        "commands": [{"machine": str(number), "command": text or ""} for number, text in own_commands.items()],
        "gpu": list(job.gpu_names),
        "min_vram": str(job.min_gpu_ram_gb) if job.min_gpu_ram_gb else "",
        "num_gpus": str(job.num_gpus or 1),
        "machine": "cpu" if job.cpu_only else "gpu",
        "cpu_cores": "" if job.cpu_cores is None else str(job.cpu_cores),
        "memory_gb": "" if job.memory_gb is None else str(job.memory_gb),
        "disk_gb": str(job.disk_gb),
        "data_in_gb": "" if job.data_in_gb is None else str(job.data_in_gb),
        "data_out_gb": "" if job.data_out_gb is None else str(job.data_out_gb),
        "max_wait_minutes": str(job.max_wait_minutes),
        "on_max_wait": job.on_max_wait.value,
        "max_runtime_minutes": str(job.max_runtime_minutes),
        "inputs": "\n".join(job.input_names or []),
        "checkpoints_from": job.checkpoints_from or "",
        "provider": job.provider,
        "model": job.model_name or "",
        "split_model": "on" if job.model_split else "",
    }
    if job.definition_build is not None:
        posted.update(image=compute_jobs.DEFAULT_IMAGE, definition=str(job.definition_build.definition_id))
    if job.sif_upload_id is not None:
        posted.update(image=compute_jobs.DEFAULT_IMAGE, sif=str(job.sif_upload_id))
    if job.smoke_minutes:
        posted.update(smoke="on", smoke_minutes=str(job.smoke_minutes))
    if job.checkpoint_upload_minutes:
        posted["checkpoint_upload_minutes"] = str(job.checkpoint_upload_minutes)
    if job.whole.max_spend_cents:
        posted["max_spend"] = f"{job.whole.max_spend_cents / 100:.2f}"
    if job.workspace_id is not None:
        # "Run again" on a box continues its workspace.
        posted["workspace"] = str(job.workspace_id)
    if job.interruptible:
        posted["interruptible"] = "on"
    if job.is_limit_order:
        posted.update(order="limit", limit=_rate_text(job.target_microusd))
    else:
        if job.on_outbid is ComputeOutbid.HOLD:
            posted["on_outbid"] = "hold"  # not what this order does by itself
        posted.update(order="range", target=_rate_text(job.target_microusd), max=_rate_text(job.max_microusd))
        info = providers.info(job.provider)
        if info is not None and not info.capabilities.bids:
            posted["limit"] = posted["max"]  # the one price the form's script shows there
    return posted


def _one_price(posted: dict) -> bool:
    """Whether the form's price is its limit. Where the provider takes no bids, the form's script sends no order, and
    shows only the limit."""
    return posted.get("order", "limit" if "limit" in posted else "range") == "limit"


def _machine_commands(rows: list[dict[str, str]]) -> dict[int, str]:
    found: dict[int, str] = {}
    for row in rows:
        number = _int(row["machine"], "machine_commands", "machine")
        if number in found:
            raise ValidationFailed({"machine_commands": f"Machine {number} has two commands."})
        found[number] = row["command"]
    return found


@router.post("/projects/{project_id}/compute", dependencies=[Depends(verify_csrf_token)])
def submit_job(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    registry: Annotated[Registry, Depends(get_registry)],
    form: PostedForm,
):
    _require_compute()
    project = _project(db_session, actor, project_id)
    # A browser sends the lines of a text field with CRLF, and `sh` on the machine would take each CR for text.
    posted = {key: str(value).replace("\r\n", "\n") for key, value in form.items() if key != "csrf_token"}
    others = [name.strip() for name in posted.pop("gpu_other", "").split(",")]
    posted["gpu"] = list(dict.fromkeys(name for name in [*map(str, form.getlist("gpu")), *others] if name))
    posted["commands"] = [
        {"machine": str(number).strip(), "command": str(text).replace("\r\n", "\n")}
        for number, text in zip(form.getlist("command_machine"), form.getlist("machine_command"), strict=False)
        if str(number).strip() or str(text).strip()
    ]
    try:
        kind = ComputeJobKind.BOX if posted.get("kind") == "box" else ComputeJobKind.JOB
        min_vram = posted.get("min_vram", "").strip()
        fixed_price, bids = _follow_provider(db_session, weave_client, project, posted)
        # CPU only: the GPU fields are hidden and not read (as the price fields of the order not chosen).
        cpu_only = posted.get("machine") == "cpu"
        cores, memory = posted.get("cpu_cores", "").strip(), posted.get("memory_gb", "").strip()
        data_in, data_out = posted.get("data_in_gb", "").strip(), posted.get("data_out_gb", "").strip()
        upload_every = posted.get("checkpoint_upload_minutes", "").strip()
        spend_cap = posted.get("max_spend", "").strip()
        inputs = [line.strip() for line in posted.get("inputs", "").splitlines() if line.strip()]
        holds = bids and posted.get("interruptible") == "on"
        default_smoke = str(smoke.DEFAULT_SMOKE_MINUTES)
        if fixed_price:
            target = high = 0  # `compute_jobs.prepare` fills it in
            on_outbid = ComputeOutbid.MOVE
            data_in = data_out = ""
        elif _one_price(posted):
            target = high = _rate(posted.get("limit", ""), "limit")
            # On demand, or where the provider sets the price, a job is never outbid, so there's nothing to hold: the
            # limit is just the most it pays.
            on_outbid = ComputeOutbid.HOLD if holds else ComputeOutbid.MOVE
        else:
            target, high = _rate(posted.get("target", ""), "target"), _rate(posted.get("max", ""), "max")
            on_outbid = ComputeOutbid.MOVE
        if holds and posted.get("on_outbid"):  # not as the order does by itself
            on_outbid = ComputeOutbid(posted["on_outbid"])
        posted["name"] = posted.get("name", "").strip() or compute_jobs.default_name(
            db_session, project.id, kind, posted.get("command")
        )
        spec = JobSpec(
            name=posted["name"],
            image=posted.get("image", "").strip(),
            command=posted.get("command") or None,
            machines=_int(posted.get("machines", "1"), "machines", "machines"),
            machine_commands=_machine_commands(posted["commands"]),
            kind=kind,
            gpu_names=() if cpu_only else tuple(posted["gpu"]),
            min_gpu_ram_gb=_int(min_vram, "min_gpu_ram_gb", "GPU memory") if min_vram and not cpu_only else None,
            num_gpus=0 if cpu_only else _int(posted.get("num_gpus", "1"), "num_gpus", "GPUs"),
            cpu_cores=_int(cores, "cpu_cores", "CPU cores") if cores else None,
            memory_gb=_int(memory, "memory_gb", "memory") if memory else None,
            disk_gb=_int(posted.get("disk_gb", "32"), "disk_gb", "disk"),
            target_microusd=target,
            max_microusd=high,
            interruptible=posted.get("interruptible") == "on",
            max_wait_minutes=_int(posted.get("max_wait_minutes", "720"), "max_wait_minutes", "max wait"),
            on_max_wait=ComputeEscalation(posted.get("on_max_wait", "keep_waiting")),
            max_runtime_minutes=_int(posted.get("max_runtime_minutes", "480"), "max_runtime_minutes", "max runtime"),
            on_outbid=on_outbid,
            data_in_gb=_int(data_in, "data_in_gb", "data into the machine") if data_in else None,
            data_out_gb=_int(data_out, "data_out_gb", "data out of the machine") if data_out else None,
            inputs=tuple(compute_inputs.check_names(inputs)),
            # As for the model: a box's form hides the field.
            checkpoints_from=posted.get("checkpoints_from", "").strip() or None if kind is ComputeJobKind.JOB else None,
            model=posted.get("model", "").strip() or None if kind is ComputeJobKind.JOB else None,
            split_model=posted.get("split_model") == "on",
            smoke_minutes=_int(
                posted.get("smoke_minutes") or default_smoke, "smoke_minutes", "the smoke test's minutes"
            )
            if posted.get("smoke") == "on"
            else None,
            # Blank (or a box, whose form hides the field) keeps the default.
            checkpoint_upload_minutes=_int(upload_every, "checkpoint_upload_minutes", "checkpoint upload interval")
            if upload_every and kind is ComputeJobKind.JOB
            else None,
            max_spend_cents=_spend_cap(spend_cap) if spend_cap else None,
            provider=posted.get("provider") or None,
            definition_id=_chosen_id(posted, "definition", "a definition file"),
            sif_id=_chosen_id(posted, "sif", "an uploaded SIF"),
            **_workspace_fields(posted, kind),
        )
        # As for the model: a box's form hides the fields.
        is_job = kind is ComputeJobKind.JOB
        sweep = sweeps.parse(posted.get("sweep", ""), posted.get("copies", "")) if is_job else sweeps.Sweep()
        code = posted.get("code", "").strip() if is_job else ""
        store = get_compute_store() if spec.needs_store or code else None
        if code:
            spec = code_folders.apply(store, project, spec, code)
        if posted.get("action") == "estimate":
            # Only the price: nothing is queued, and the form comes back as it was.
            spec = compute_jobs.prepare(db_session, weave_client, project, spec, store=store)
            report = compute_jobs.validate_spec(
                max(sweeps.expand(spec, sweep), key=lambda run: len(run.command or "")),
                cap_cents=hourly_cap_cents(project, get_settings()),
                registry=registry,
                session=db_session,
                project=project,
            )
            spec = replace(spec, min_cuda_major=report.min_cuda_major)
            policy = compute_settings.effective_policy(db_session, project)
            files_bytes = compute_jobs.inputs_size(store, project, spec)
            queued = 1 if spec.smoke_minutes else sweep.jobs
            now = datetime.now(UTC)
            fit = compute_jobs.machine_fit_of(
                db_session, project, spec, report, files_bytes=files_bytes, jobs=queued, now=now
            )
            estimate = job_costs.estimate(
                db_session,
                spec,
                transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
                now=datetime.now(UTC),
                inputs_bytes=files_bytes,
            )
            quote = None if estimate.fixed else live_quote.start(db_session, project, spec)
            live_table = live_quote.start_table(db_session)
            return _form_page(
                request,
                db_session,
                project,
                weave_client,
                posted=posted,
                estimate=estimate,
                quote=quote,
                live_table=live_table,
                image_warnings=report.warnings,
                estimate_jobs=queued,
                fit=fit,
                fit_names=actor.is_admin,
            )
        jobs = compute_jobs.submit_jobs(
            db_session,
            actor,
            project=project,
            spec=spec,
            sweep=sweep,
            cap_cents=hourly_cap_cents(project, get_settings()),
            now=datetime.now(UTC),
            weave_client=weave_client,
            confirm_transfer_cost=posted.get("confirm_transfer_cost") == "on",
            ask_fit=posted.get("confirm_fit") != "on",
            store=store,
            registry=registry,
        )
    except TooFewMachines as exc:
        db_session.rollback()
        return _form_page(
            request, db_session, project, weave_client, posted=posted, fit_ask=exc.fit, fit_names=actor.is_admin
        )
    except ConfirmationRequired as exc:
        db_session.rollback()
        return _form_page(request, db_session, project, weave_client, posted=posted, transfer_warning=exc.message)
    except (ValidationFailed, ValueError) as exc:
        db_session.rollback()
        errors = (
            exc.errors if isinstance(exc, ValidationFailed) else {"on_max_wait": "Choose what happens after the wait."}
        )
        if _one_price(posted):
            # A limit order's one price is both the target and the max: show their errors on it.
            for field in ("target", "max"):
                if field in errors:
                    errors.setdefault("limit", errors.pop(field))
        return _form_page(request, db_session, project, weave_client, errors=errors, posted=posted, status_code=422)
    except StorageError:
        db_session.rollback()
        errors = {"inputs": "Krater's storage didn't answer, so the inputs couldn't be checked. Try again in a minute."}
        return _form_page(request, db_session, project, weave_client, errors=errors, posted=posted, status_code=503)
    except InvalidState as exc:
        # Something about the project, not a field (its budget, how many jobs it may queue): the form comes back
        # filled in, since the same job may go through once that's sorted out.
        db_session.rollback()
        return _form_page(
            request, db_session, project, weave_client, errors={"form": exc.message}, posted=posted, status_code=409
        )
    db_session.commit()
    job = jobs[0]
    if job.provider == "partner":
        kick_compute()
    if job.model is not None and not job.model.ready:
        kick_model_fetch()
    fixed = provider_settings.machine_rate(db_session, job.provider) is not None
    waits_for = (
        f"{job.machines} machines are free"
        if job.machines > 1
        else "a machine is free"
        if fixed
        else "an offer at or under your price appears"
    )
    if len(jobs) > 1:
        names = f"{job.whole.name} to {jobs[-1].whole.name}"
        flash(request, f"Queued {len(jobs)} jobs, {names}. Each starts when {waits_for}.", "success")
        return RedirectResponse(f"/projects/{project.id}/compute", status_code=303)
    if spec.smoke_minutes and sweep.jobs > 1:
        flash(
            request,
            f"Queued the first of the {sweep.jobs} jobs, as a smoke test for all of them. When it has passed, choose "
            "Run again on this page and untick the smoke test: that queues them all.",
            "success",
        )
        return RedirectResponse(f"/projects/{project.id}/compute/{job.id}", status_code=303)
    flash(request, f"Queued. It starts when {waits_for}.", "success")
    return RedirectResponse(f"/projects/{project.id}/compute/{job.id}", status_code=303)


@router.get("/projects/{project_id}/compute/live-prices")
def live_table_status(
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
):
    """The form's "Cheapest now" column as it stands, for the form to poll (static/js/compute-form.js). The team
    only."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        raise NotAllowed("Only the project's team can run jobs on its budget.")
    return live_prices.view_table(db_session)


@router.get("/projects/{project_id}/compute/quotes/{key}")
def quote_status(
    project_id: uuid.UUID,
    key: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
):
    """A live price check's answer, for the form's estimate to poll (static/js/compute-form.js). The team only."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        raise NotAllowed("Only the project's team can run jobs on its budget.")
    shown = live_quote.poll(db_session, key)
    if shown is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return shown


#: How far back a job's page charts its machine's use.
MACHINE_USE_HOURS = 24
#: The newest figures count as "now" for this long; older ones say when they're from.
MACHINE_USE_FRESH = timedelta(minutes=5)
_GB = 1024**3
_MB = 1024**2


def _machine_use(session: Session, job: ComputeJob, *, now: datetime) -> dict | None:
    """What a job's page shows of its machines' resource use (`krater.compute.metrics`): the newest figures and
    charts of the last MACHINE_USE_HOURS, each minute's mean with its peak. None for a job that never had a machine."""
    if not job.instances:
        return None
    start = now - timedelta(hours=MACHINE_USE_HOURS)
    rows = compute_metrics.for_job(session, job, since=start)
    charts = []

    def chart(caption: str, points, *, y_max: float, unit: str, limit: float | None = None, part=None) -> None:
        svg = metric_chart_svg(
            points, title=caption, start=start, end=now, y_max=y_max, unit=unit, limit=limit, part=part
        )
        if svg:
            charts.append({"caption": caption, "svg": svg})

    def top(points, floor: float) -> float:
        """A y-axis top that fits every peak (and `floor`, a limit), with a little room."""
        return max([floor, 1e-9, *(p if p is not None else m for _, m, p in points)]) * 1.05

    cpu = [
        (r.sampled_at, r.cpu_cores / r.cpu_limit * 100, (r.cpu_peak_cores or r.cpu_cores) / r.cpu_limit * 100)
        for r in rows
        if r.cpu_cores is not None and r.cpu_limit
    ]
    chart("CPU, % of the cores it may use", cpu, y_max=100, unit="%")
    mem = [(r.sampled_at, r.mem_bytes / _GB, (r.mem_peak_bytes or r.mem_bytes) / _GB) for r in rows if r.mem_bytes]
    mem_limit = max((r.mem_limit_bytes or 0 for r in rows), default=0) / _GB
    chart("Memory, GB", mem, y_max=top(mem, mem_limit), unit="", limit=mem_limit or None)

    with_gpus = [r for r in rows if r.gpus]
    util = []
    for r in with_gpus:
        known = [g for g in r.gpus if "util" in g]
        if known:
            mean = sum(g["util"] for g in known) / len(known)
            util.append((r.sampled_at, mean, max(g.get("util_peak", g["util"]) for g in known)))
    several = any(len(r.gpus) > 1 for r in with_gpus)
    caption = "GPU use, % (mean of its GPUs; the band reaches the busiest GPU's peak)" if several else "GPU use, %"
    chart(caption, util, y_max=100, unit="%")
    vram = [
        (
            r.sampled_at,
            sum(g.get("mem_bytes", g.get("mem_peak_bytes", 0)) for g in r.gpus) / _GB,
            sum(g.get("mem_peak_bytes", g.get("mem_bytes", 0)) for g in r.gpus) / _GB,
        )
        for r in with_gpus
        if any("mem_peak_bytes" in g or "mem_bytes" in g for g in r.gpus)
    ]
    vram_total = max((sum(g.get("mem_total_bytes", 0) for g in r.gpus) for r in with_gpus), default=0) / _GB
    chart(
        "GPU memory, GB" + (" (all its GPUs)" if several else ""),
        vram,
        y_max=top(vram, vram_total),
        unit="",
        limit=vram_total or None,
    )

    net, sync = [], []
    for r in rows:
        mean, peak = compute_metrics.network_bps(r)
        if mean is not None:
            net.append((r.sampled_at, mean / _MB, (peak or mean) / _MB))
            sync.append(compute_metrics.sync_bps(r) / _MB)
    synced = any(sync)
    chart(
        "Network, MB/s received and sent" + ("; shaded: Krater's restores and saves" if synced else ""),
        net,
        y_max=top(net, 0),
        unit="",
        part=sync if synced else None,
    )
    return {
        "latest": compute_metrics.latest(rows),
        "fresh": bool(rows) and now - rows[-1].sampled_at <= MACHINE_USE_FRESH,
        "charts": charts,
        "hours": MACHINE_USE_HOURS,
        "synced": synced,
    }


@router.get("/projects/{project_id}/compute/{job_id}")
def job_page(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],  # it shows or signs the job's files
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    attempt: int | None = None,
):
    """`attempt`: whose output to show, instead of the newest one's that has any."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    now = datetime.now(UTC)
    is_box = job.kind is ComputeJobKind.BOX
    box_admins = box_access.admins(db_session, now=now) if is_box else []
    box_admin_names = sorted(people.names(weave_client, box_admins).values(), key=str.casefold)
    events = list(
        db_session.scalars(
            sa.select(ComputeEvent).where(ComputeEvent.job_id == job.id).order_by(ComputeEvent.seq.desc()).limit(100)
        )
    )
    live = [row for row in job.instances if row.is_live]
    charged = [row.transfer_charged_microusd for row in job.instances if row.transfer_charged_microusd is not None]
    is_team = _is_team(actor, project)
    policy = compute_settings.effective_policy(db_session, project)
    fit = machine_fit.of_waiting(db_session, job, now=now)
    estimate = job_costs.estimate(
        db_session, job, transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb, now=now
    )
    instance = live[-1] if live else None
    box = None
    if is_box:
        rate = boxes.hourly_rate_microusd(instance) if instance is not None else 0
        box = {
            "rate_microusd": rate,
            "day_cents": boxes.per_day_cents(rate),
            "destroy_at": boxes.destroy_at(db_session, instance, policy.box_destroy_hours, now=now),
            "saved_at": boxes.last_saved(job),
            "save_minutes": boxes.WORKSPACE_SAVE_MINUTES,
            "trouble": boxes.save_trouble(instance),
            "files": instance.workspace_files if instance is not None else None,
            "bytes": instance.workspace_bytes if instance is not None else None,
            "workspace": job.workspace,
            "ending": job.end_requested_at is not None and job.state is ComputeJobState.RUNNING,
        }
    can_read_files = compute_files.can_read(actor, project)
    files, log, files_error = [], None, False
    if can_read_files:
        store = get_compute_store()
        try:
            files = compute_files.list_files(store, actor, job=job)
            log = compute_files.log_tail(store, actor, job=job, attempt=attempt)
        except StorageError:
            files_error = True
    # The job's own usual gap between saves: overdue only after it (`krater.compute.save_rhythm`).
    save_gap = (
        save_rhythm.job_gap_minutes(db_session, job, since=preparing.command_since(job))
        if job.kind is ComputeJobKind.JOB and job.state is ComputeJobState.RUNNING
        else None
    )
    # For the team and admins: a reviewer doesn't see who was in a team's job.
    shells = job_shell.history(db_session, job) if job_shell.possible(job) and (is_team or actor.is_admin) else []
    priority = queue_priority.of_job(db_session, job)
    scan, image = None, image_scan.image_of(job)
    if get_settings().compute_image_scans and image is not None:
        scan = image_scan.find(db_session, image)
    return templates.TemplateResponse(
        request,
        "compute/job.html",
        {
            "project": project,
            "job": job,
            "is_live": job.state.value not in OVER
            or (job.cluster is not None and (not job.cluster.is_final or job.cluster.saving)),
            "protection": clusters.protection(db_session, job.cluster) if job.cluster is not None else None,
            # Admins only: not passed to anyone else's page at all.
            "link_speeds": clusters.link_speeds(db_session, job.cluster, now=now)
            if job.cluster is not None and actor.is_admin
            else None,
            "public_links": clusters.public_links(db_session, job.cluster)
            if job.cluster is not None and actor.is_admin
            else None,
            "kept_from_clusters": partner_usage.kept_from_clusters(db_session, job, now=now)
            if actor.is_admin
            and job.cluster is not None
            and job.provider == partner_usage.PROVIDER
            and job.cluster.state in (ComputeClusterState.QUEUED, ComputeClusterState.REPLACING)
            else 0,
            "fit": fit,
            "fit_names": actor.is_admin,
            "without_disk": partner_usage.without_disk(db_session, job, now=now)
            if actor.is_admin
            and fit is None  # which says that too
            and job.provider == partner_usage.PROVIDER
            and (
                job.cluster.state in (ComputeClusterState.QUEUED, ComputeClusterState.REPLACING)
                if job.cluster is not None
                else job.state is ComputeJobState.QUEUED
            )
            else [],
            "events": events,
            "image_scan": scan if scan is not None and scan.scanned_at is not None else None,
            "sif_checks_skipped": sif_upload.CHECKS_SKIPPED,
            "sif_not_scanned": sif_upload.NOT_SCANNED
            if job.sif_upload is not None and sif_upload.unscanned(db_session, job.sif_upload, get_settings())
            else None,
            # Said only when it isn't Normal: most projects never hear of it.
            "priority": queue_priority.LEVELS[priority] if priority != queue_priority.NORMAL else None,
            "longest_runtime": provider_settings.max_runtime(db_session, job.provider),
            "image_findings": image_scan.for_page(scan) if scan is not None else None,
            "instance": instance,
            "preparing": preparing.words(db_session, job),
            "box": box,
            "transfer_charged_cents": -(-sum(charged) // compute_jobs.MICROUSD_PER_CENT) if charged else None,
            "estimate": estimate,
            "smoke_of_sweep": sweeps.kept(db_session, job) if job.smoke_minutes else None,
            "costs": job_costs.breakdown(job),
            "checkpoint_upload_default": compute_jobs.DEFAULT_CHECKPOINT_UPLOAD_MINUTES,
            "checkpoints": _checkpoint_freshness(files, job, now=datetime.now(UTC), gap_minutes=save_gap),
            "can_cancel": (is_team or actor.is_admin)
            and (
                not job.cluster.is_final
                if job.cluster is not None
                else job.is_active or job.state is ComputeJobState.QUEUED
            ),
            # A running box can end after a save ("End box"); "End now" (cancel) skips it.
            "can_end": (is_team or actor.is_admin)
            and is_box
            and job.state is ComputeJobState.RUNNING
            and job.end_requested_at is None,
            "can_rerun": is_team and actor.is_member,
            "can_copy": job_copies.can_copy(actor, job),
            "can_go_on": is_team and actor.is_member and _can_go_on(job, files),
            "can_mark_final": (result_archive.enabled() or result_archive.is_kept(db_session, project))
            and result_archive.can_mark(db_session, actor, job),
            "shell_sessions": shells,
            "shell_names": people.names(weave_client, [row.user for row in shells]) if shells else {},
            "shell_open": next((row for row in shells if row.ended_at is None), None),
            "shell_reasons": job_shell.REASONS,
            "may_open_shell": job_shell.possible(job)
            and job.state is ComputeJobState.RUNNING
            and job_shell.may_open(actor, job),
            "why_no_shell": job_shell.why_not_now(db_session, job, now=datetime.now(UTC)),
            "current_user_id": actor.user.id,
            "can_end_shell": is_team or actor.is_admin,
            "can_stop": (is_team or actor.is_admin)
            and job.kind is ComputeJobKind.BOX
            and job.state is ComputeJobState.RUNNING,
            "override": compute_jobs.is_override(actor, job.project),
            "can_resume": (is_team or actor.is_admin)
            and job.kind is ComputeJobKind.BOX
            and job.state is ComputeJobState.STOPPED,
            **_move_context(db_session, actor, job, None if files_error else files, now=now, gap_minutes=save_gap),
            "escalations": ESCALATION_LABELS,
            "can_read_files": can_read_files,
            "files": files,
            "log": log,
            "log_attempts": compute_files.log_attempts(files),
            "asked_attempt": attempt,
            "download_url": f"/projects/{project.id}/compute/{job.id}/downloads",
            "download_name": _file_name(job.name, job.id),
            "download_kinds": [area for area in compute_files.AREAS if any(file.area == area for file in files)],
            "files_error": files_error,
            **(_delete_context(db_session, actor, job) if files and not files_error else {}),
            "files_deleted": compute_files.deletion(db_session, job) if can_read_files else None,
            # Of an ended job whose last files aren't all stored: what there is to go on from.
            "stored_checkpoint_at": max(
                (f.modified for f in files if f.area == "checkpoints" and f.modified is not None), default=None
            ),
            "box_admin_names": box_admin_names,
            "admin_on_box": actor.is_admin and any(user.id == actor.user.id for user in box_admins),
            "access_runner_ok": box_access.runner_takes_key_updates(live[-1] if live else None),
            "admin_has_keys": actor.is_admin and bool(ssh_keys.authorized_keys_for(db_session, actor.user.id)),
            "is_admin": actor.is_admin,
            # Members and reviewers see only "Partner compute" (docs/compute/partner.md), so they never get these.
            "partner_sites": partner_usage.codes_for_job(job) if actor.is_admin else {},
            "image_reference": _pinned_reference(job.image, live[-1].image_digest if live else None),
            "machine_use": _machine_use(db_session, job, now=now) if can_read_files else None,
        },
    )


def _delete_context(session: Session, actor: Actor, job: ComputeJob) -> dict:
    """For the job page's "Delete files": whether to offer it, why it can't be now, which kinds of files a job still
    to finish reads, and the finished jobs that started from its checkpoints."""
    if not compute_files.can_delete(actor, job.project):
        return {}
    blocked = compute_files.not_yet(job) or compute_files.finished_note(job.project)
    # An admin may delete whatever the rules say, with a reason: they see what would stop the team, as warnings.
    show = blocked is None or actor.is_admin
    return {
        "can_delete_files": True,
        "delete_blocked": blocked,
        "can_override": actor.is_admin,
        "files_in_use": {area: jobs for area, jobs in compute_files.in_use(session, job).items() if jobs}
        if show
        else {},
        "started_from_this": compute_files.started_from(session, job)
        if show and job.kind is ComputeJobKind.JOB
        else [],
        "archive_note": _archive_note(session, job),
    }


def _archive_note(session: Session, job: ComputeJob) -> str | None:
    """What deleting a job's files means for the result archive, where it would copy them."""
    if job.kind is not ComputeJobKind.JOB or job.smoke_minutes:
        return None
    project = job.project
    if project.finished_at is None:
        if not result_archive.enabled():
            return None
        return (
            "When the project is completed, Krater's admins keep a copy of its jobs' results: what you delete now "
            "isn't in it."
        )
    if result_archive.is_kept(session, project):
        return (
            "Krater's admins keep a copy of this project's results, made on its file deletion date: what you delete "
            "before then isn't in it."
        )
    return None


#: The most rows a folder of a job's files shows on its page; `krater download` gets everything. A form posts at most
#: 1,000 fields (Starlette's limit, which FastAPI applies before a route runs), so every row of a page ticked, with the
#: form's other fields, must stay below it.
JOB_FILE_ROWS_SHOWN = 990


def _job_file_rows(
    files: list[compute_files.JobFile], folder: str, readers: dict[tuple[str, str], list[ComputeJob]]
) -> list[dict]:
    """What is directly in `folder` of a job's files ("" is the top, with a folder for each kind): subfolders with how
    many files and bytes are under each, then files. Each row has the jobs still to finish that read it or something
    under it: those can't be deleted now."""
    prefix = f"{folder}/" if folder else ""
    dirs: dict[str, dict] = {}
    others = []
    for f in files:
        path = compute_files.path_of(f)
        if not path.startswith(prefix):
            continue
        name, sep, _ = path[len(prefix) :].partition("/")
        users = readers.get((f.area, f.name), [])
        if sep:
            row = dirs.setdefault(
                name,
                {
                    "kind": "dir",
                    "name": name,
                    "path": prefix + name + "/",
                    "files": 0,
                    "size_bytes": 0,
                    "modified": None,
                    "readers": [],
                },
            )
            row["files"] += 1
            row["size_bytes"] += f.size_bytes
            if f.modified and (row["modified"] is None or f.modified > row["modified"]):
                row["modified"] = f.modified
            row["readers"] += [job for job in users if job not in row["readers"]]
            continue
        others.append(
            {
                "kind": "file",
                "name": name,
                "path": path,
                "area": f.area,
                "file": f.name,
                "files": 1,
                "size_bytes": f.size_bytes,
                "modified": f.modified,
                "readers": users,
            }
        )
    by_name = lambda row: row["name"].casefold()  # noqa: E731
    top = [dirs[area] for area in compute_files.AREAS if area in dirs] if not folder else []
    return top or sorted(dirs.values(), key=by_name) + sorted(others, key=by_name)


@router.get("/projects/{project_id}/compute/{job_id}/files")
def job_files_page(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],  # it shows and signs the job's files
    path: str = "",
):
    """A job's stored files a folder at a time (`?path=checkpoints/step-100`), to download, or to tick and delete."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    compute_files.require_read(actor, project)
    folder = path.strip("/")
    files, files_error = [], False
    try:
        files = compute_files.list_files(get_compute_store(), actor, job=job)
    except StorageError:
        files_error = True
    can_delete = compute_files.can_delete(actor, project) and bool(files)
    blocked = (compute_files.not_yet(job) or compute_files.finished_note(project)) if can_delete else None
    # An admin may tick anything, with a reason; the team only what no rule keeps.
    selectable = can_delete and (blocked is None or actor.is_admin)
    readers = compute_files.readers(db_session, job, files) if selectable else {}
    rows = _job_file_rows(files, folder, readers)
    parts = folder.split("/") if folder else []
    crumbs = [{"name": part, "path": "/".join(parts[: i + 1])} for i, part in enumerate(parts)]
    return templates.TemplateResponse(
        request,
        "compute/job_files.html",
        {
            "project": project,
            "job": job,
            "folder": folder,
            "crumbs": crumbs,
            "rows": rows[:JOB_FILE_ROWS_SHOWN],
            "more": max(0, len(rows) - JOB_FILE_ROWS_SHOWN),
            "file_count": len(files),
            "stored_bytes": sum(f.size_bytes for f in files),
            "files_error": files_error,
            "can_delete": can_delete,
            "selectable": selectable,
            "can_override": actor.is_admin,
            "delete_blocked": blocked,
            "files_deleted": compute_files.deletion(db_session, job),
            "started_from_this": compute_files.started_from(db_session, job)
            if selectable and job.kind is ComputeJobKind.JOB
            else [],
            "archive_note": _archive_note(db_session, job),
            "download_url": f"/projects/{project.id}/compute/{job.id}/downloads",
            "download_name": _file_name(job.name, job.id),
            "download_kinds": [area for area in compute_files.AREAS if any(f.area == area for f in files)],
        },
    )


@router.post("/projects/{project_id}/compute/{job_id}/files/delete", dependencies=[Depends(verify_csrf_token)])
def delete_job_files(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    areas: Annotated[list[str], Form()] = [],  # noqa: B006 - FastAPI copies a form default
    paths: Annotated[list[str], Form()] = [],  # noqa: B006
    folder: Annotated[str | None, Form()] = None,  # posted from the files page: go back to that folder
    confirm: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",  # an admin's, to delete whatever the rules say
):
    """Delete a finished job's outputs, checkpoints and logs: whole kinds from the job page (`areas`), or the files and
    folders ticked on its files page (`paths`). `compute_files.delete_files` has the rules."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    if folder is None:
        back = f"/projects/{project.id}/compute/{job.id}#files"
    else:
        back = f"/projects/{project.id}/compute/{job.id}/files" + (
            f"?path={url_quote(folder.strip('/'))}" if folder else ""
        )
    if not areas and not paths:
        flash(request, "Choose which of its files to delete.", "error")
        return RedirectResponse(back, status_code=303)
    if confirm != "on":
        flash(request, "Tick the box to confirm, then delete.", "error")
        return RedirectResponse(back, status_code=303)
    try:
        gone = compute_files.delete_files(
            db_session,
            get_compute_store(),
            actor,
            job=job,
            areas=areas or None,
            paths=paths or None,
            reason=reason if actor.is_admin else None,
            now=datetime.now(UTC),
        )
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        message = exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values())
        flash(request, message, "error")
        return RedirectResponse(back, status_code=303)
    db_session.commit()
    noun = "file" if gone.files == 1 else "files"
    flash(request, f"Deleted {gone.files:,} stored {noun} ({format_size(gone.bytes)}) of {job.whole.name}.", "success")
    return RedirectResponse(back, status_code=303)


@router.get("/projects/{project_id}/compute/{job_id}/metrics.csv")
def job_metrics_csv(
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    """Every minute of resource use Krater keeps for the job's machines, one line per minute and GPU. For the team and
    admins, like the job's files."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    if not compute_files.can_read(actor, project):
        raise NotAllowed("Only the project's team and admins can read a job's machine use.")
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(compute_metrics.CSV_COLUMNS)
    writer.writerows(compute_metrics.csv_rows(compute_metrics.for_job(db_session, job)))
    return Response(
        out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="krater-{job.id}-metrics.csv"'},
    )


@router.get("/projects/{project_id}/compute/{job_id}/files/{area}/{name:path}")
def job_file(
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    area: str,
    name: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],  # it shows or signs the job's files
):
    """Download one of the job's files: a redirect to a URL signed for 15 minutes, made on the click."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    url = compute_files.download_url(get_compute_store(), actor, job=job, area=area, name=name)
    return RedirectResponse(url, status_code=303)


@router.get("/projects/{project_id}/files")
def project_files_page(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],  # it shows what the project stores
):
    """Everything the project stores: inputs, workspaces, jobs' files, against its quota. Team and admins only."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    try:
        files = project_files.summary(db_session, get_compute_store(), actor, project)
    except StorageError:
        files = None
    return templates.TemplateResponse(
        request,
        "compute/files.html",
        {
            "project": project,
            "files": files,
            "is_team": _is_team(actor, project),
            "is_admin": actor.is_admin,
            "areas": project_files.JOB_AREAS,
            "finished_files_days": compute_settings.org_limits(db_session).finished_files_days,
            # The notice for a project still going, and for one that finished: only a completed one is archived.
            "results_archived": result_archive.is_kept(db_session, project)
            if project.finished_at is not None
            else result_archive.enabled(),
        },
    )


def _workspace(session: Session, actor: Actor, project_id: uuid.UUID, workspace_id: uuid.UUID):
    project = _project(session, actor, project_id)
    return project, workspaces.get(session, actor, project, workspace_id)


#: The most rows a workspace's folder shows on the page; `krater download` gets everything.
WORKSPACE_ROWS_SHOWN = 2000


@router.get("/projects/{project_id}/files/workspaces/{workspace_id}")
def workspace_page(
    request: Request,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],  # it shows a workspace's files
    path: str = "",
):
    """One workspace's files, a folder at a time (`?path=`), with download links and Delete."""
    _require_compute()
    project, workspace = _workspace(db_session, actor, project_id, workspace_id)
    folder = path.strip("/")
    shown, files_error = None, False
    try:
        shown = workspaces.listing(get_compute_store(), workspace)
    except StorageError:
        files_error = True
    rows = _folder_rows(shown.entries if shown else [], folder)
    crumbs = []
    if folder:
        parts = folder.split("/")
        crumbs = [{"name": part, "path": "/".join(parts[: i + 1])} for i, part in enumerate(parts)]
    holder = workspaces.holder(db_session, workspace)
    return templates.TemplateResponse(
        request,
        "compute/workspace.html",
        {
            "project": project,
            "workspace": workspace,
            "holder": holder,
            "rows": rows[:WORKSPACE_ROWS_SHOWN],
            "more": max(0, len(rows) - WORKSPACE_ROWS_SHOWN),
            "crumbs": crumbs,
            "has_manifest": shown.has_manifest if shown else True,
            "file_count": sum(1 for e in shown.entries if e.kind == "file") if shown else 0,
            "stored_bytes": shown.stored_bytes if shown else 0,
            "files_error": files_error,
            "can_continue": _is_team(actor, project) and actor.is_member,
            "can_delete": _is_team(actor, project) or actor.is_admin,
            "is_admin": actor.is_admin,
            "download_url": f"/projects/{project.id}/files/workspaces/{workspace.id}/downloads",
            "download_name": _file_name(workspace.name, workspace.id),
        },
    )


def _file_name(name: str, own_id: uuid.UUID) -> str:
    """For the ZIP file with all of a job's or a workspace's files, and the folder in it."""
    return f"{re.sub(r'[^A-Za-z0-9._-]+', '-', name).strip('-.')[:60] or 'krater'}-{str(own_id)[:8]}"


def _folder_rows(entries: list[workspaces.WorkspaceEntry], folder: str) -> list[dict]:
    """What is directly in `folder` of a workspace: its subfolders (with how many files and bytes are under each,
    whether or not the manifest names the folder itself), then its files and symlinks."""
    prefix = f"{folder}/" if folder else ""
    dirs: dict[str, dict] = {}
    others = []
    for entry in entries:
        if not entry.path.startswith(prefix) or entry.path == folder:
            continue
        rest = entry.path[len(prefix) :]
        name, sep, _ = rest.partition("/")
        if sep or entry.kind == "dir":
            row = dirs.setdefault(
                name,
                {"kind": "dir", "name": name, "path": prefix + name, "files": 0, "size_bytes": 0, "modified": None},
            )
            if sep and entry.kind == "file":
                row["files"] += 1
                row["size_bytes"] += entry.size_bytes
            continue
        others.append(
            {
                "kind": entry.kind,
                "name": name,
                "path": entry.path,
                "size_bytes": entry.size_bytes,
                "target": entry.target,
                "modified": datetime.fromtimestamp(entry.mtime_ns / 1e9, UTC) if entry.mtime_ns else None,
            }
        )
    by_name = lambda row: row["name"].casefold()  # noqa: E731
    return sorted(dirs.values(), key=by_name) + sorted(others, key=by_name)


@router.get("/projects/{project_id}/files/workspaces/{workspace_id}/download/{path:path}")
def workspace_file(
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    path: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],  # it signs a workspace's file
):
    """Download one file of a workspace: a redirect to a URL signed for 15 minutes, made on the click."""
    _require_compute()
    _, workspace = _workspace(db_session, actor, project_id, workspace_id)
    return RedirectResponse(workspaces.download_url(get_compute_store(), workspace, path), status_code=303)


@router.post("/projects/{project_id}/files/workspaces/{workspace_id}/delete", dependencies=[Depends(verify_csrf_token)])
def delete_workspace(
    request: Request,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    confirm: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",  # an admin's, to delete one that a box holds
):
    _require_compute()
    project, workspace = _workspace(db_session, actor, project_id, workspace_id)
    back = f"/projects/{project.id}/files/workspaces/{workspace.id}"
    if confirm != "on":
        flash(request, "Tick the box to confirm, then delete.", "error")
        return RedirectResponse(back, status_code=303)
    try:
        count = workspaces.delete(
            db_session,
            get_compute_store(),
            actor,
            workspace=workspace,
            now=datetime.now(UTC),
            reason=reason if actor.is_admin else None,
        )
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        flash(request, exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values()), "error")
        return RedirectResponse(back, status_code=303)
    db_session.commit()
    flash(request, f"Deleted the workspace {workspace.name} ({count:,} stored files).", "success")
    return RedirectResponse(f"/projects/{project.id}/files", status_code=303)


def _copy_page(
    request: Request,
    job: ComputeJob,
    *,
    posted: dict,
    errors: dict[str, str],
    ask: str | None = None,
    fit_ask: machine_fit.Fit | None = None,
    code: int = 200,
):
    """The form of an admin's changed copy (`krater.services.job_copies`), filled in from the job or as it was sent.
    `ask`, `fit_ask`: what a costly data transfer, or too few machines, needs a tick for."""
    return templates.TemplateResponse(
        request,
        "compute/copy.html",
        {
            "project": job.project,
            "job": job,
            "posted": posted,
            "errors": errors,
            "ran_before": job_copies.ran_before(job),
            "waits": job.whole.state.value == "queued",
            "transfer_warning": ask,
            "fit_ask": fit_ask,
        },
        status_code=code,
    )


def _copy_source(session: Session, actor: Actor, project_id: uuid.UUID, job_id: uuid.UUID) -> ComputeJob:
    job = _job(session, _project(session, actor, project_id), job_id)
    job_copies.check(actor, job)
    return job


@router.get("/projects/{project_id}/compute/{job_id}/copy")
def copy_job_form(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    _require_compute()
    try:
        job = _copy_source(db_session, actor, project_id, job_id)
    except InvalidState as exc:
        flash(request, exc.message, "error")
        return RedirectResponse(f"/projects/{project_id}/compute/{job_id}", status_code=303)
    return _copy_page(request, job, posted=_posted_from(job), errors={})


@router.post("/projects/{project_id}/compute/{job_id}/copy", dependencies=[Depends(verify_csrf_token)])
def copy_job(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    registry: Annotated[Registry, Depends(get_registry)],
    form: PostedForm,
):
    """An admin's changed copy of a team's job."""
    _require_compute()
    # As in `submit_job`: a browser sends CRLF, and `sh` on the machine would take each CR for text.
    posted = {key: str(value).replace("\r\n", "\n") for key, value in form.items() if key != "csrf_token"}
    posted["commands"] = [
        {"machine": str(number).strip(), "command": str(text).replace("\r\n", "\n")}
        for number, text in zip(form.getlist("command_machine"), form.getlist("machine_command"), strict=False)
    ]
    try:
        job = _copy_source(db_session, actor, project_id, job_id)
    except InvalidState as exc:
        flash(request, exc.message, "error")
        return RedirectResponse(f"/projects/{project_id}/compute/{job_id}", status_code=303)
    source = job.id
    if posted.get("seen_state") != job.whole.state.value:
        # Sent twice, or from an old page: the job that it would have replaced is over, and this would be one more copy.
        flash(request, "The job changed since you opened that page, so nothing was queued. Look at it again.", "error")
        return RedirectResponse(f"/projects/{project_id}/compute/{source}", status_code=303)
    errors, ask, fit_ask, code = {}, None, None, 422
    try:
        changes = job_copies.Changes(
            machines=_int(posted.get("machines") or str(job.machines), "machines", "machines"),
            disk_gb=_int(posted.get("disk_gb", ""), "disk_gb", "disk"),
            max_runtime_minutes=_int(posted.get("max_runtime_minutes", ""), "max_runtime_minutes", "max runtime"),
            command=posted.get("command", ""),
            # An emptied one: that machine runs the same as the others.
            machine_commands=_machine_commands([row for row in posted["commands"] if row["command"].strip()]),
            from_checkpoints=posted.get("from_checkpoints") == "on",
        )
        copied = job_copies.copy(
            db_session,
            actor,
            job=job,
            changes=changes,
            reason=posted.get("reason", ""),
            cap_cents=hourly_cap_cents(job.project, get_settings()),
            now=datetime.now(UTC),
            weave_client=weave_client,
            confirm_restart=posted.get("confirm_restart") == "on",
            confirm_transfer_cost=posted.get("confirm_transfer_cost") == "on",
            ask_fit=posted.get("confirm_fit") != "on",
            store=get_compute_store() if job_copies.needs_store(job, changes) else None,
            registry=registry,
        )
    except job_copies.RestartRequired as exc:
        errors = {"confirm_restart": exc.message}
    except TooFewMachines as exc:
        fit_ask, code = exc.fit, 200
    except ConfirmationRequired as exc:
        ask, code = exc.message, 200
    except ValidationFailed as exc:
        errors = exc.errors
    except StorageError:
        errors, code = {"form": "Krater's storage didn't answer. Try again in a minute."}, 503
    except InvalidState as exc:
        errors, code = {"form": exc.message}, 409
    else:
        summary = copied.summary
        db_session.commit()
        new = copied.job
        after_copy(new, actor, reason=posted["reason"].strip(), what=summary)
        flash(request, f"{summary} The team is told.", "success")
        return RedirectResponse(f"/projects/{project_id}/compute/{new.id}", status_code=303)
    db_session.rollback()
    job = db_session.get(ComputeJob, source)
    return _copy_page(request, job, posted=posted, errors=errors, ask=ask, fit_ask=fit_ask, code=code)


_ACTIONS = {
    "cancel": (compute_jobs.cancel_job, "Cancelled. Its machine, if any, is destroyed within a minute."),
    "end": (
        compute_jobs.end_box,
        "Ending: the box saves /workspace, then its machine is destroyed. Its workspace stays.",
    ),
    "stop": (compute_jobs.stop_box, "Stopping: the box saves /workspace first."),
    "resume": (compute_jobs.resume_box, "Resuming on the same machine."),
    "move": (compute_jobs.move_box, "Starting it elsewhere from its last saved workspace."),
    "end-shell": (job_shell.end_shell, "The shell is ending: it is gone within a minute."),
    "mark-final": (result_archive.mark_final, "Marked as a final run."),
    "stay": (job_moves.stop, "The job stays where it is."),
    "unmark-final": (result_archive.unmark_final, "No longer marked as a final run."),
}


@router.post("/projects/{project_id}/compute/{job_id}/limits", dependencies=[Depends(verify_csrf_token)])
def job_limits(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    form: PostedForm,
):
    """The job page's "Change limits": its max runtime and spend cap (blank: no cap)."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    try:
        raw_runtime = str(form.get("max_runtime_minutes", "")).strip()
        try:
            runtime = int(raw_runtime) if raw_runtime else None
        except ValueError:
            raise ValidationFailed({"max_runtime_minutes": "Give the max runtime in whole minutes."}) from None
        raw_cap = str(form.get("max_spend", "")).strip()
        changed = compute_jobs.change_limits(
            db_session,
            actor,
            job=job,
            now=datetime.now(UTC),
            max_runtime_minutes=runtime,
            max_spend_cents=_spend_cap(raw_cap) if raw_cap else None,
            reason=str(form.get("reason", "")),
        )
    except (ValidationFailed, InvalidState) as exc:
        db_session.rollback()
        text = "; ".join(exc.errors.values()) if isinstance(exc, ValidationFailed) else exc.message
        flash(request, text, "error")
    else:
        db_session.commit()
        if changed:
            after_override(job, actor, "limits", reason=str(form.get("reason", "")), changed="; ".join(changed))
        flash(request, ("Changed: " + "; ".join(changed) + ".") if changed else "Nothing to change.", "success")
    return RedirectResponse(f"/projects/{project.id}/compute/{job.id}", status_code=303)


@router.post("/projects/{project_id}/compute/{job_id}/{action}", dependencies=[Depends(verify_csrf_token)])
def job_action(
    request: Request,
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    action: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    reason: Annotated[str, Form()] = "",
    wait: Annotated[str, Form()] = "",
    machine: Annotated[str, Form()] = "",
    confirm_loss: Annotated[str, Form()] = "",
):
    """`reason`: an admin's, for the team's job. The others are for the move of a running job
    (`krater.services.job_moves`)."""
    _require_compute()
    if action not in _ACTIONS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    service, message = _ACTIONS[action]
    try:
        # Resuming starts paying for the GPU again, so it checks the team's verification in Weave.
        extra = {"weave_client": weave_client} if action == "resume" else {}
        with_reason = action in compute_jobs.AUDIT_OVERRIDES or action == "end-shell"
        if with_reason:
            extra["reason"] = reason
        if action == "move" and job.kind is ComputeJobKind.JOB:
            service, message = job_moves.move, "Moving. Its history below says how it goes."
            extra |= {
                "files": job_moves.stored_files(get_compute_store(), actor, job),
                "wait": bool(wait),
                "machine": machine,
                "confirm_loss": bool(confirm_loss),
            }
        service(db_session, actor, job=job, now=datetime.now(UTC), **extra)
    except ConfirmationRequired as exc:
        db_session.rollback()
        flash(request, f"{exc.message} To move it anyway, confirm that below.", "error")
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        text = "; ".join(exc.errors.values()) if isinstance(exc, ValidationFailed) else exc.message
        flash(request, text, "error")
    else:
        db_session.commit()
        if with_reason and (action != "end-shell" or reason):
            after_override(job, actor, action, reason=reason)
        if action in ("move", "stay") and job.provider == "partner":
            kick_compute()
        flash(request, message, "success")
    return RedirectResponse(f"/projects/{project.id}/compute/{job.id}", status_code=303)


@router.get("/pricing/history")
def price_history_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    gpu: str = "",
    rental: str = "bid",
    days: int = 7,
):
    settings = get_settings()
    gpus = settings.price_history_gpus
    gpu = gpu if gpu in gpus else (gpus[0] if gpus else "")
    rental_type = "ondemand" if rental == "ondemand" else "bid"
    days = days if days in (1, 7, 30) else 7
    samples = price_history.series(
        db_session, gpu_name=gpu, rental_type=rental_type, since=datetime.now(UTC) - timedelta(days=days)
    )
    points = [
        PricePoint(s.sampled_at, s.min_microusd, s.p10_microusd, s.median_microusd)
        for s in samples
        if s.min_microusd is not None and s.p10_microusd is not None and s.median_microusd is not None
    ]
    kind = "bid" if rental_type == "bid" else "on-demand"
    # As `krater prices` lists them: the cheapest first, and the ones nobody offers last.
    now_rows = sorted(
        price_history.latest(db_session),
        key=lambda s: (s.min_microusd is None, s.min_microusd or 0, s.gpu_name, s.rental_type),
    )
    return templates.TemplateResponse(
        request,
        "pricing/history.html",
        {
            "gpus": gpus,
            "gpu": gpu,
            "rental": rental_type,
            "days": days,
            "points": points,
            "latest": [s for s in now_rows if s.offer_count],
            "unoffered": sorted({s.gpu_name for s in now_rows} - {s.gpu_name for s in now_rows if s.offer_count}),
            "disk_gb": settings.price_history_disk_gb,
            "chart": price_chart_svg(points, title=f"{gpu} {kind} price per hour, last {days} days"),
        },
    )


__all__ = ["router"]
