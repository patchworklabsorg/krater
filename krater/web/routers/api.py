"""Krater's API for the `krater` command (`cli/`, docs/compute/cli.md): a member's projects, jobs, boxes, secrets and
prices, as JSON.

Every route but `cli-config` takes only `Authorization: Bearer <token>`: a Weave access token the CLI got for its own
public Weave app (`KRATER_WEAVE_CLI_CLIENT_ID`), checked with Weave on each request (`WeaveClient.cli_token_sub`,
cached for a minute). Never the session cookie, so these routes need no CSRF token and a page can't call them on a
member's behalf. The user is then authorized like any page: a Weave directory lookup by `sub`, fresh for anything
that changes state. Errors are JSON `{"error": ...}`. Only with compute on (`KRATER_COMPUTE_MODE=vast`) and the CLI's
app configured; otherwise every route is a 404. The public `/api/v1/stats/accelerator-hours` isn't one of these
(`krater.web.routers.stats`).
"""

from __future__ import annotations

import enum
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from krater.compute import auto_build, job_shell, preparing, runner_api, sif_upload
from krater.compute.image_room import room_for
from krater.config import get_settings
from krater.db import get_session
from krater.models import ComputeEscalation, ComputeEvent, ComputeJob, ComputeJobKind, ComputeOutbid, Project, User
from krater.models.compute_job import one_row_each
from krater.providers.money import microusd_to_usd, usd_to_microusd
from krater.registry import Registry, get_registry
from krater.services import (
    boxes,
    compute_files,
    compute_inputs,
    compute_jobs,
    compute_settings,
    definition_files,
    job_compare,
    job_copies,
    job_costs,
    job_moves,
    machine_fit,
    model_requests,
    people,
    price_history,
    project_files,
    project_secrets,
    project_updates,
    provider_settings,
    saved_files,
    sweeps,
    teams,
    workspaces,
)
from krater.services import projects as project_service
from krater.services import users as user_service
from krater.services.actor import Actor
from krater.services.compute_jobs import JobSpec
from krater.services.errors import (
    ConfirmationRequired,
    DomainError,
    InvalidState,
    NotAllowed,
    NotAMember,
    NotFound,
    ValidationFailed,
)
from krater.services.launch_rules import LAUNCHABLE_STATUSES, hourly_cap_cents
from krater.storage import StorageError, get_compute_store, get_job_image_store
from krater.weave import WeaveClient, WeaveUnavailableError, get_weave_client
from krater.web import live_quote
from krater.web.routers import sifs
from krater.worker.app import after_copy, after_override, kick_compute, kick_model_fetch, slack_post_project_update

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")

#: Doorkeeper's out-of-band redirect: Weave shows the code and the member pastes it into the CLI.
OOB_REDIRECT_URI = "urn:ietf:wg:oauth:2.0:oob"
CLI_SCOPES = "openid profile"


def _enabled() -> None:
    settings = get_settings()
    if not settings.compute_on or not settings.weave_cli_client_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def _error(status_code: int, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status_code)


def api_actor(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
) -> Actor:
    _enabled()
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in with `krater login`.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        sub = weave_client.cli_token_sub(token.strip())
    except WeaveUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Weave is unavailable") from exc
    if sub is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your sign-in has expired or was revoked. Run `krater login`.",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )
    user = db_session.scalar(sa.select(User).where(User.weave_sub == sub))
    if user is None:
        # Krater creates its user record at the first browser sign-in, from Weave's id_token. Ask for that once
        # rather than build a second way to create accounts.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Sign in to Krater in a browser once, then try again."
        )
    try:
        return user_service.authorize(db_session, weave_client, user, fresh=request.method not in ("GET", "HEAD"))
    except NotAMember as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=exc.message) from exc
    except WeaveUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Weave is unavailable") from exc


Me = Annotated[Actor, Depends(api_actor)]
Db = Annotated[Session, Depends(get_session)]


def _is_team(actor: Actor, project: Project) -> bool:
    return teams.on_team(project, actor.user.id)


def _project(session: Session, actor: Actor, project_id: uuid.UUID) -> Project:
    try:
        project = project_service.get_project(session, project_id=project_id)
    except NotFound:
        project = None
    if project is None or not (_is_team(actor, project) or actor.is_reviewer or actor.is_admin):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No project {project_id}.")
    return project


def _job(session: Session, actor: Actor, job_id: uuid.UUID) -> ComputeJob:
    job = session.get(ComputeJob, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No job {job_id}.")
    _project(session, actor, job.project_id)
    return job


def _rate(value: int | None) -> str | None:
    return None if value is None else str(microusd_to_usd(value).quantize(Decimal("0.0001")))


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _unsaved_json(trouble: saved_files.Trouble | None) -> dict | None:
    """`certain` false: files may be missing, and nobody knows."""
    if trouble is None:
        return None
    return {"message": trouble.text, "certain": trouble.certain, "areas": sorted(trouble.areas)}


def _job_json(job: ComputeJob, *, detail: bool = False, session: Session | None = None) -> dict:
    # A cluster job is answered for by the row of any of its machines: machine 1's in lists.
    whole = job.whole
    # Not finished before its results are stored: who waits for the end downloads them next.
    saving = job.cluster is not None and job.cluster.saving
    unsaved = saved_files.whole_warning(job)
    # Also in the reason, which every `krater` that is already installed shows.
    reason = " ".join(filter(None, [whole.state_reason, unsaved.text if unsaved is not None else None])) or None
    data: dict[str, Any] = {
        "id": str(job.id),
        "project_id": str(job.project_id),
        "name": whole.name,
        "kind": job.kind.value,
        "provider": job.provider,
        "machines": job.machines,
        "state": "running" if saving else whole.state.value,
        "state_reason": "Its machines store their results." if saving else reason,
        # What of its last files Krater doesn't have (`krater.services.saved_files`). Null: nothing known to be missing.
        "unsaved": _unsaved_json(unsaved),
        "image": job.image,
        "checkpoints_from": job.checkpoints_from,
        "model": job.model_name,
        "split_model": job.model_split,
        "gpu_names": list(job.gpu_names),
        "num_gpus": job.num_gpus,
        "cpu_cores": job.cpu_cores,
        "memory_gb": job.memory_gb,
        "disk_gb": job.disk_gb,
        "data_in_gb": job.data_in_gb,
        "data_out_gb": job.data_out_gb,
        "target_usd_per_hour": _rate(job.target_microusd),
        "max_usd_per_hour": _rate(job.max_microusd),
        "limit_order": job.is_limit_order,
        "on_outbid": job.on_outbid.value,
        "interruptible": job.interruptible,
        "spend_cents": whole.spend_cents,
        "exit_code": job.exit_code,
        "smoke_minutes": job.smoke_minutes,
        # Null: the default (`checkpoint_upload_minutes_effective` says what that is).
        "checkpoint_upload_minutes": job.checkpoint_upload_minutes,
        "checkpoint_upload_minutes_effective": runner_api.checkpoint_sync_seconds(job) // 60,
        "max_spend_cents": whole.max_spend_cents,
        "workspace": _workspace_ref(job.workspace) if job.workspace is not None else None,
        "end_requested": job.end_requested_at is not None,
        "queued_at": _iso(job.queued_at),
        "started_at": _iso(whole.started_at),
        "ended_at": _iso(whole.ended_at),
    }
    if detail:
        if job.cluster is not None:
            data["cluster"] = {
                "number": job.cluster_number,
                "restarts": job.cluster.restarts,
                "resume_step": job.cluster.resume_step,
                "members": [
                    {
                        "number": row.cluster_number,
                        "id": str(row.id),
                        "state": row.state.value,
                        "state_reason": row.state_reason,
                        "exit_code": row.exit_code,
                        "unsaved": _unsaved_json(saved_files.warning(row)),
                    }
                    for row in job.cluster.members
                ],
            }
        # While it waits for its model or image: how many machines can run it (`krater.services.machine_fit`).
        data["fit"] = _fit_json(machine_fit.of_waiting(session, job, now=datetime.now(UTC)))
        why_not = job_shell.why_not_now(session, job, now=datetime.now(UTC))
        # Whether a shell can open in it now (`POST /jobs/{id}/shell`), and else why not.
        data["shell"] = {"ready": why_not is None, "why_not": why_not}
        live = [row for row in job.instances if row.is_live]
        row = live[-1] if live else None
        data["started_at"] = _iso(job_compare.started_at(job))
        data["command"] = job.command
        data["max_runtime_minutes"] = job.max_runtime_minutes
        data["min_gpu_ram_gb"] = job.min_gpu_ram_gb
        data["max_wait_minutes"] = job.max_wait_minutes
        data["on_max_wait"] = job.on_max_wait.value
        data["inputs"] = list(job.input_names or [])
        data["inputs_bytes"] = job.named_inputs_bytes
        # What it was queued with, as a submit body: `krater rerun` posts it again (with a new name, if given).
        data["spec"] = submit_body(job)
        if provider_settings.machine_rate(session, job.provider) is not None:
            # A fixed price is the provider's, not the member's: run again, the job pays today's, also when it's higher.
            for price in ("target_usd_per_hour", "max_usd_per_hour", "limit_usd_per_hour"):
                data["spec"].pop(price, None)
        data["machine"] = (
            None
            if row is None
            else {
                "gpu": row.gpu_name,
                "usd_per_hour": _rate(row.gpu_microusd + row.disk_microusd),
                # What it costs in its current state: a stopped box bills only its disk.
                "usd_per_hour_now": _rate(boxes.hourly_rate_microusd(row)),
                "state": row.state.value,
                "ssh_host": row.ssh_host,
                "ssh_port": row.ssh_port,
            }
        )
        if job.kind is ComputeJobKind.BOX:
            policy = compute_settings.effective_policy(session, job.project)
            data["box"] = {
                "destroy_at": _iso(boxes.destroy_at(session, row, policy.box_destroy_hours, now=datetime.now(UTC))),
                "destroy_after_hours": policy.box_destroy_hours,
                "workspace_saved_at": _iso(boxes.last_saved(job)),
                "workspace_save_minutes": boxes.WORKSPACE_SAVE_MINUTES,
                "workspace_files": row.workspace_files if row is not None else None,
                "workspace_bytes": row.workspace_bytes if row is not None else None,
                "save_trouble": _trouble_json(boxes.save_trouble(row)),
            }
        events = session.scalars(
            sa.select(ComputeEvent).where(ComputeEvent.job_id == job.id).order_by(ComputeEvent.seq.desc()).limit(50)
        )
        data["events"] = [{"at": _iso(e.at), "kind": e.kind, "message": e.message} for e in events]
        data["estimate"] = _estimate_json(session, job.project, job)
        data["costs"] = [
            {
                "label": line.label,
                "estimate_microusd": line.estimate_microusd,
                "charged_microusd": line.charged_microusd,
            }
            for line in job_costs.breakdown(job).lines
        ]
    return data


def _workspace_ref(workspace) -> dict:
    return {"id": str(workspace.id), "name": workspace.name}


def _trouble_json(trouble) -> dict | None:
    if trouble is None:
        return None
    return {"error": trouble.error, "failures": trouble.failures, "at": _iso(trouble.at)}


def submit_body(job: ComputeJob) -> dict[str, Any]:
    """The body that queues the same job again through `POST /projects/{id}/jobs`."""
    command, own_commands = compute_jobs.cluster_commands(job)
    body: dict[str, Any] = {
        "name": job.whole.name,
        "image": job.image,
        "command": command,
        "kind": job.kind.value,
        "gpu_names": list(job.gpu_names),
        "min_gpu_ram_gb": job.min_gpu_ram_gb,
        "num_gpus": job.num_gpus,
        "cpu_cores": job.cpu_cores,
        "memory_gb": job.memory_gb,
        "disk_gb": job.disk_gb,
        "interruptible": job.interruptible,
        "max_wait_minutes": job.max_wait_minutes,
        "on_max_wait": job.on_max_wait.value,
        "max_runtime_minutes": job.max_runtime_minutes,
        "on_outbid": job.on_outbid.value,
        "data_in_gb": job.data_in_gb,
        "data_out_gb": job.data_out_gb,
        "inputs": list(job.input_names or []),
        "provider": job.provider,
    }
    if job.checkpoints_from:
        body["checkpoints_from"] = job.checkpoints_from
    if job.model_name:
        body["model"] = job.model_name
        if job.model_split:
            body["split_model"] = True
    if job.definition_build is not None:
        body.update(image=None, definition=str(job.definition_build.definition_id))
    if job.sif_upload_id is not None:
        body.update(image=None, sif=str(job.sif_upload_id))
    if job.smoke_minutes:
        body["smoke_minutes"] = job.smoke_minutes
    if job.checkpoint_upload_minutes:
        body["checkpoint_upload_minutes"] = job.checkpoint_upload_minutes
    if job.whole.max_spend_cents:
        body["max_spend_cents"] = job.whole.max_spend_cents
    if job.machines > 1:
        body["machines"] = job.machines
        if own_commands:
            body["machine_commands"] = {str(number): text for number, text in own_commands.items()}
    if job.workspace_id is not None:
        # Queued again (`krater rerun`), a box continues its workspace.
        body["workspace"] = str(job.workspace_id)
    if job.is_limit_order:
        body["limit_usd_per_hour"] = _rate(job.target_microusd)
    else:
        body["target_usd_per_hour"] = _rate(job.target_microusd)
        body["max_usd_per_hour"] = _rate(job.max_microusd)
    return body


def _estimate_json(session: Session, project: Project, shape, *, inputs_bytes: int | None = None) -> dict:
    policy = compute_settings.effective_policy(session, project)
    estimate = job_costs.estimate(
        session,
        shape,
        transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
        now=datetime.now(UTC),
        inputs_bytes=inputs_bytes,
    )
    return {**estimate.as_json(), "summary": estimate.summary()}


def _fit_json(fit: machine_fit.Fit | None) -> dict | None:
    """Counts only: a machine's name is for admins."""
    return None if fit is None else fit.as_json()


def _spec(body: dict, *, session: Session, project: Project, weave_client: WeaveClient) -> JobSpec:
    """A job spec from a submit body. Raises `ValidationFailed`. A box's `workspace` (an id, an id's first 8+
    characters, or a name) is looked up in `project`; without one, `workspace_name` names its new workspace. A body
    needs no price where the provider's is fixed."""
    gpus = body.get("gpu_names", [])
    if not isinstance(gpus, list) or not all(isinstance(g, str) and len(g) <= 100 for g in gpus) or len(gpus) > 50:
        raise ValidationFailed({"gpu_names": "Give a list of GPU model names."})
    command = body.get("command")
    if command is not None and not isinstance(command, str):
        raise ValidationFailed({"command": "Give the command as one string."})
    inputs = body.get("inputs") or []
    if not isinstance(inputs, list) or not all(isinstance(n, str) and len(n) <= 512 for n in inputs):
        raise ValidationFailed({"inputs": "Give a list of input names."})
    if "limit_usd_per_hour" in body:
        # A limit order: one price it starts at or under and never pays more than, and it holds its machine
        # when outbid rather than starting over elsewhere.
        if "target_usd_per_hour" in body or "max_usd_per_hour" in body:
            raise ValidationFailed({"limit_usd_per_hour": "Give a limit, or a target and a max, not both."})
        target = high = _price(body, "limit_usd_per_hour")
        # On demand, or where the provider sets the price, a job is never outbid: a limit is just the most it pays.
        holds = body.get("interruptible", True) and ("on_outbid" in body or _bids(body, session, project, weave_client))
        outbid_default = (ComputeOutbid.HOLD if holds else ComputeOutbid.MOVE).value
    elif not {"target_usd_per_hour", "max_usd_per_hour"} & body.keys() and _fixed_price(
        body, session, project, weave_client
    ):
        target = high = 0  # `compute_jobs.prepare` fills it in
        outbid_default = ComputeOutbid.MOVE.value
    else:
        target, high = _price(body, "target_usd_per_hour"), _price(body, "max_usd_per_hour")
        outbid_default = ComputeOutbid.MOVE.value
    return JobSpec(
        name=str(body.get("name", "")),
        image=str(body.get("image") or "").strip(),
        definition_id=_definition(body, session, project),
        sif_id=_sif(body, session, project),
        command=command or None,
        machines=_int(body, "machines", 1),
        machine_commands=_machine_commands(body),
        kind=ComputeJobKind.BOX if body.get("kind") == "box" else ComputeJobKind.JOB,
        gpu_names=tuple(gpus),
        min_gpu_ram_gb=_int(body, "min_gpu_ram_gb", None),
        num_gpus=_int(body, "num_gpus", 1),
        cpu_cores=_int(body, "cpu_cores", None),
        memory_gb=_int(body, "memory_gb", None),
        disk_gb=_int(body, "disk_gb", 32),
        target_microusd=target,
        max_microusd=high,
        interruptible=bool(body.get("interruptible", True)),
        max_wait_minutes=_int(body, "max_wait_minutes", 12 * 60),
        on_max_wait=_choice(body, "on_max_wait", ComputeEscalation, "keep_waiting"),
        max_runtime_minutes=_int(body, "max_runtime_minutes", 8 * 60),
        on_outbid=_choice(body, "on_outbid", ComputeOutbid, outbid_default),
        data_in_gb=_int(body, "data_in_gb", None),
        data_out_gb=_int(body, "data_out_gb", None),
        inputs=tuple(compute_inputs.check_names(inputs)),
        smoke_minutes=_int(body, "smoke_minutes", None),
        checkpoint_upload_minutes=_int(body, "checkpoint_upload_minutes", None),
        max_spend_cents=_int(body, "max_spend_cents", None),
        provider=_provider(body),
        checkpoints_from=_optional_str(body, "checkpoints_from", "Give the job's id as a string."),
        model=_optional_str(body, "model", "Give the model's name as a string, such as Qwen/Qwen3-8B."),
        split_model=body.get("split_model") is True,
        **_workspace_spec(body, session, project),
    )


def _optional_str(body: dict, field: str, message: str) -> str | None:
    value = body.get(field)
    if value is not None and not isinstance(value, str):
        raise ValidationFailed({field: message})
    return value or None


def _machine_commands(body: dict) -> dict[int, str]:
    """`{"1": "bash main.sh"}`: the commands of the machines that run another one."""
    value = body.get("machine_commands") or {}
    if not isinstance(value, dict) or not all(
        number.isdecimal() and len(number) <= 4 and isinstance(text, str) for number, text in value.items()
    ):
        raise ValidationFailed({"machine_commands": 'Give the commands by machine number, like {"1": "bash main.sh"}.'})
    return {int(number): text for number, text in value.items()}


def _fixed_price(body: dict, session: Session, project: Project, weave_client: WeaveClient) -> bool:
    """Whether the job's provider has one price for every machine."""
    chosen = provider_settings.resolve(session, weave_client, project, _provider(body))
    return chosen is not None and provider_settings.machine_rate(session, chosen.name) is not None


def _bids(body: dict, session: Session, project: Project, weave_client: WeaveClient) -> bool:
    """Whether the job's provider takes bids, so that a limit order can hold its machine when it's outbid."""
    chosen = provider_settings.resolve(session, weave_client, project, _provider(body))
    return chosen is None or chosen.capabilities.bids


def _definition(body: dict, session: Session, project: Project) -> uuid.UUID | None:
    """The definition file a submit names: a version number of `project`, or a file's id."""
    value = body.get("definition")
    if value is None:
        return None
    if body.get("image"):
        raise ValidationFailed({"definition": "Give an image or a definition file, not both."})
    if isinstance(value, int) and not isinstance(value, bool):
        found = [each.id for each in definition_files.for_project(session, project) if each.version == value]
        if not found:
            raise ValidationFailed({"definition": f"The project has no definition file version {value}."})
        return found[0]
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise ValidationFailed({"definition": "Give a definition file's version number or id."}) from None


def _sif(body: dict, session: Session, project: Project) -> uuid.UUID | None:
    """The uploaded SIF a submit names: its id, or the name of a ready one of `project`."""
    ref = body.get("sif")
    if ref is None:
        return None
    if body.get("image") or body.get("definition") is not None:
        raise ValidationFailed({"sif": "Give one of an image, a definition file and an uploaded SIF."})
    if not isinstance(ref, str):
        raise ValidationFailed({"sif": "Give an uploaded SIF's name or id."})
    return sif_upload.find(session, project, ref)


def _provider(body: dict) -> str | None:
    """The `provider` a submit names (`None`: the only one the project may use)."""
    value = body.get("provider")
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 32:
        raise ValidationFailed({"provider": 'Give the provider name, like "vast".'})
    return value.strip().lower()


def _workspace_spec(body: dict, session: Session, project: Project) -> dict:
    ref, name = body.get("workspace"), body.get("workspace_name")
    if ref is None and name is None:
        return {}
    if ref is not None and name is not None:
        raise ValidationFailed({"workspace": "Continue a workspace or name a new one, not both."})
    if name is not None:
        if not isinstance(name, str):
            raise ValidationFailed({"workspace_name": "Give the workspace's name as a string."})
        return {"workspace_name": name}
    if not isinstance(ref, str):
        raise ValidationFailed({"workspace": "Give a workspace's id or name."})
    found = workspaces.find(session, project, ref)
    if found is None:
        raise ValidationFailed({"workspace": f"The project has no workspace {ref!r}."})
    return {"workspace_id": found.id, "end_holder": body.get("end_holder") is True}


async def _body(request: Request) -> dict | None:
    try:
        body = await request.json()
    except (ValueError, RecursionError):  # the second for one that is too deep
        return None
    return body if isinstance(body, dict) else None


# The JSON body (None unless an object), read on the event loop, for plain `def` handlers: FastAPI runs those in its
# threadpool, so a slow quota check (it lists the project's stored files) doesn't freeze every other request.
ApiBody = Annotated[dict | None, Depends(_body)]


@router.get("/cli-config")
def cli_config():
    """What the CLI needs to sign in: Weave's issuer and the CLI's app. Public: nothing here is secret."""
    _enabled()
    settings = get_settings()
    return {
        "issuer": settings.weave_issuer.rstrip("/"),
        "client_id": settings.weave_cli_client_id,
        "scopes": CLI_SCOPES,
        "redirect_uri": OOB_REDIRECT_URI,
        "loopback": settings.weave_cli_loopback,
    }


@router.get("/me")
def me(actor: Me):
    return {
        "name": actor.display_name,
        "email": actor.email,
        "member": actor.is_member,
        "reviewer": actor.is_reviewer,
        "admin": actor.is_admin,
    }


@router.get("/projects")
def my_projects(actor: Me, db_session: Db):
    """The projects the member is on the team of (lead or accepted member)."""
    projects = project_service.list_projects_for_user(db_session, user_id=actor.user.id, admin_tests=True)
    return {
        "projects": [
            {
                "id": str(p.id),
                "title": p.title,
                "status": p.status.value,
                "can_launch": p.status in LAUNCHABLE_STATUSES and p.funding_hold is None,
                "hourly_cap_cents": hourly_cap_cents(p, get_settings()),
            }
            for p in projects
        ]
    }


@router.get("/projects/{project_id}/jobs")
def project_jobs(project_id: uuid.UUID, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    jobs = db_session.scalars(
        sa.select(ComputeJob)
        .where(ComputeJob.project_id == project.id, one_row_each())
        .order_by(ComputeJob.created_at.desc(), ComputeJob.queued_at.desc())
    )
    return {"jobs": [_job_json(job) for job in jobs]}


def _price(body: dict, field: str) -> int:
    try:
        value = Decimal(str(body[field]))
    except (KeyError, InvalidOperation):
        raise ValidationFailed({field: "Give a price in dollars per hour, such as 0.12."}) from None
    if not value.is_finite() or not Decimal(0) < value <= Decimal(1000):
        raise ValidationFailed({field: "Give a price above zero, in dollars per hour."})
    return usd_to_microusd(value)


def _choice[E: enum.StrEnum](body: dict, field: str, kind: type[E], default: str) -> E:
    try:
        return kind(body.get(field, default))
    except ValueError:
        choices = ", ".join(member.value for member in kind)
        raise ValidationFailed({field: f"Choose one of: {choices}."}) from None


def _int(body: dict, field: str, default: int | None) -> int | None:
    value = body.get(field, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailed({field: "Give a whole number."})
    return value


@router.get("/projects/{project_id}/providers")
def project_providers(
    project_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
):
    """Where the project's jobs may run. `machine_usd_per_hour` is a provider's one price for any machine; a job there
    needs no price of its own."""
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        return _error(403, "Only the project's team can run jobs on its budget.")
    found = []
    for each in provider_settings.usable(db_session, weave_client, project):
        rate = provider_settings.machine_rate(db_session, each.name)
        found.append(
            {
                "name": each.name,
                "title": each.title,
                "machine_usd_per_hour": None if rate is None else _rate(rate),
                "max_runtime_minutes": provider_settings.max_runtime(db_session, each.name),
                "max_machines": provider_settings.max_cluster_machines(db_session, each.name) or 1,
            }
        )
    return {"providers": found}


@router.post("/projects/{project_id}/jobs", status_code=201)
def submit(
    project_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    registry: Annotated[Registry, Depends(get_registry)],
    body: ApiBody,
):
    project = _project(db_session, actor, project_id)
    if body is None:
        return _error(400, "Send a JSON object.")
    try:
        spec = _spec(body, session=db_session, project=project, weave_client=weave_client)
        job = compute_jobs.submit_job(
            db_session,
            actor,
            project=project,
            spec=spec,
            cap_cents=hourly_cap_cents(project, get_settings()),
            now=datetime.now(UTC),
            weave_client=weave_client,
            confirm_transfer_cost=body.get("confirm_transfer_cost") is True,
            store=get_compute_store() if spec.needs_store else None,
            registry=registry,
        )
    except ConfirmationRequired as exc:
        db_session.rollback()
        # Sent again with `"confirm_transfer_cost": true`, the job is queued.
        return _error(409, exc.message, confirm="confirm_transfer_cost")
    except StorageError:
        db_session.rollback()
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the job's fields.", fields=exc.errors)
    except NotAllowed as exc:
        db_session.rollback()
        return _error(403, exc.message)
    except (InvalidState, DomainError) as exc:
        db_session.rollback()
        return _error(409, exc.message)
    db_session.commit()
    if job.provider == "partner":
        kick_compute()
    if job.model is not None and not job.model.ready:
        kick_model_fetch()
    shown = {**_job_json(job), "estimate": _estimate_json(db_session, project, job)}
    # What the image's checks warn of (`krater.services.image_checks`); the job's history keeps them too.
    shown["warnings"] = list(getattr(job, "image_warnings", []))
    # Never a question here, which would stop the scripts that submit jobs: it is queued, and this says if too few
    # machines can run it.
    shown["fit"] = _fit_json(getattr(job, "machine_fit", None))
    return shown


@router.post("/projects/{project_id}/jobs/estimate")
def estimate(
    project_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    registry: Annotated[Registry, Depends(get_registry)],
    body: ApiBody,
):
    """What a job with this body may cost, what its shape cost in the last day, and how many machines can run it (`fit`,
    on partner compute). `jobs`: how many such jobs a sweep has. Queues nothing."""
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        return _error(403, "Only the project's team can run jobs on its budget.")
    if body is None:
        return _error(400, "Send a JSON object.")
    try:
        spec = _spec(body, session=db_session, project=project, weave_client=weave_client)
        store = get_compute_store() if spec.needs_store else None
        spec = compute_jobs.prepare(db_session, weave_client, project, spec, store=store)
        report = compute_jobs.validate_spec(
            spec,
            cap_cents=hourly_cap_cents(project, get_settings()),
            registry=registry,
            session=db_session,
            project=project,
        )
        spec = replace(spec, min_cuda_major=report.min_cuda_major)
        inputs_bytes = compute_jobs.inputs_size(store, project, spec)
        jobs, now = _int(body, "jobs", None) or 1, datetime.now(UTC)
    except ValidationFailed as exc:
        return _error(422, "Check the job's fields.", fields=exc.errors)
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    shown = _estimate_json(db_session, project, spec, inputs_bytes=inputs_bytes)
    shown["warnings"] = report.warnings
    jobs = max(1, min(jobs, sweeps.MAX_JOBS))
    fit = compute_jobs.machine_fit_of(db_session, project, spec, report, files_bytes=inputs_bytes, jobs=jobs, now=now)
    shown["fit"] = _fit_json(fit)
    fixed = provider_settings.machine_rate(db_session, spec.provider or "vast") is not None
    quote = None if fixed else live_quote.start(db_session, project, spec)
    if quote is not None:
        # `krater submit --estimate` polls `poll` while `status` is "checking" (krater.services.live_prices).
        shown["live"] = {**quote, "poll": f"/projects/{project.id}/jobs/quotes/{quote['key']}"}
    return shown


@router.get("/projects/{project_id}/jobs/quotes/{key}")
def quote_status(project_id: uuid.UUID, key: str, actor: Me, db_session: Db):
    """A live price check's answer (see `estimate`). The team only."""
    project = _project(db_session, actor, project_id)
    if not _is_team(actor, project):
        return _error(403, "Only the project's team can run jobs on its budget.")
    shown = live_quote.poll(db_session, key)
    if shown is None:
        return _error(404, "No such price check.")
    return shown


# -- Inputs: files the team uploads once for jobs to copy in (`compute_inputs`) ------------------------------------


@router.get("/projects/{project_id}/inputs")
def list_inputs(project_id: uuid.UUID, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    try:
        files = compute_inputs.list_inputs(get_compute_store(), project.id)
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    return {"inputs": [{"name": f.name, "size_bytes": f.size_bytes} for f in files]}


@router.post("/projects/{project_id}/inputs/upload")
def begin_input_upload(project_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    """Where to upload input `name` of `size` bytes: one presigned PUT `url`, or `parts` for a multipart upload
    finished with `/inputs/complete`. Within the project's storage quota."""
    project = _project(db_session, actor, project_id)
    size = (body or {}).get("size")
    if body is None or not isinstance(size, int) or isinstance(size, bool):
        return _error(400, "Send a JSON object with name and size.")
    try:
        upload = compute_inputs.begin_upload(
            db_session,
            get_compute_store(),
            actor,
            project=project,
            name=str(body.get("name", "")),
            size=size,
            now=datetime.now(UTC),
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the upload.", fields=exc.errors)
    except StorageError:
        db_session.rollback()
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    db_session.commit()
    return upload


@router.post("/projects/{project_id}/inputs/complete")
def complete_input_upload(project_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    body = body or {}
    etags = body.get("etags") if isinstance(body.get("etags"), list) else []
    try:
        compute_inputs.complete_upload(
            get_compute_store(),
            actor,
            project=project,
            name=str(body.get("name", "")),
            upload_id=str(body.get("upload_id", "")),
            etags=etags,
        )
    except ValidationFailed as exc:
        return _error(422, "Check the upload.", fields=exc.errors)
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    return {"ok": True}


@router.delete("/projects/{project_id}/inputs/{name:path}")
def delete_input(project_id: uuid.UUID, name: str, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    try:
        deleted = compute_inputs.delete_input(db_session, get_compute_store(), actor, project=project, name=name)
    except ValidationFailed as exc:
        return _error(404, exc.errors.get("name", "No such input."))
    except StorageError:
        db_session.rollback()
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    db_session.commit()
    return {"deleted": deleted}


@router.get("/jobs/{job_id}")
def job_detail(job_id: uuid.UUID, actor: Me, db_session: Db):
    return _job_json(_job(db_session, actor, job_id), detail=True, session=db_session)


@router.get("/jobs/{job_id}/logs")
def job_logs(job_id: uuid.UUID, actor: Me, db_session: Db, attempt: int | None = None, bytes: int = 65536):
    """The end of the job's output log (`bytes` of it, at most 1 MB): the latest attempt's, or `attempt`'s."""
    job = _job(db_session, actor, job_id)
    try:
        tail = compute_files.log_tail(
            get_compute_store(), actor, job=job, attempt=attempt, max_bytes=max(1, min(bytes, 1024 * 1024))
        )
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    # The newest attempt, so a client can say when it has no output yet and an earlier one's is shown.
    latest = job.attempts or None
    # What its machine does until the command runs. Only for the attempt that it runs now.
    doing = preparing.words(db_session, job) if attempt in (None, latest) else None
    if tail is None:
        return {
            "attempt": attempt,
            "text": "",
            "size_bytes": 0,
            "truncated": False,
            "latest_attempt": latest,
            "preparing": doing,
        }
    return {
        "attempt": tail.attempt,
        "text": tail.text,
        "size_bytes": tail.size_bytes,
        "truncated": tail.truncated,
        "latest_attempt": latest,
        "preparing": doing,
    }


@router.get("/jobs/{job_id}/files")
def job_files(job_id: uuid.UUID, actor: Me, db_session: Db):
    """The job's outputs, checkpoints and logs, each with a download URL that works for 15 minutes."""
    job = _job(db_session, actor, job_id)
    store = get_compute_store()
    try:
        downloads = compute_files.list_downloads(store, actor, job=job)
        return {
            "files": [{"area": f.area, "name": f.name, "size_bytes": f.size_bytes, "url": url} for f, url in downloads]
        }
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")


def _strings(body: dict, key: str) -> list[str] | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(each, str) for each in value):
        raise ValidationFailed({key: f"Give {key} as a list of strings."})
    return value


@router.post("/jobs/{job_id}/files/delete")
def delete_job_files(job_id: uuid.UUID, actor: Me, db_session: Db, body: ApiBody):
    """Delete some of a finished job's stored files (`krater delete-files`): `{"paths": ["outputs/model.bin",
    "checkpoints/step-100/"]}` (a folder ends in /), or whole kinds, `{"areas": ["outputs", "checkpoints", "logs"]}`.
    Exactly one of the two, not empty, and nothing else but an admin's `"reason"`: a body that names nothing deletes
    nothing, never everything. Refused while a job still to finish reads any of them, unless an admin gives the reason
    (`compute_files.delete_files`)."""
    job = _job(db_session, actor, job_id)
    if body is None:
        return _error(422, 'Send a JSON object: {"paths": [...]} or {"areas": [...]}.')
    asked = [key for key in ("paths", "areas") if key in body]
    if len(asked) != 1 or set(body) - {"paths", "areas", "reason"}:
        return _error(
            422,
            "Check which files to delete.",
            fields={"paths": 'Send exactly one of "paths" or "areas", and nothing else but an admin\'s "reason".'},
        )
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return _error(422, "Check which files to delete.", fields={"reason": "Give the reason as a string."})
    try:
        values = _strings(body, asked[0])
        if not values:
            raise ValidationFailed({asked[0]: "Name at least one."})
        gone = compute_files.delete_files(
            db_session,
            get_compute_store(),
            actor,
            job=job,
            areas=values if asked[0] == "areas" else None,
            paths=values if asked[0] == "paths" else None,
            reason=reason,
            now=datetime.now(UTC),
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check which files to delete.", fields=exc.errors)
    except InvalidState as exc:
        db_session.rollback()
        return _error(409, exc.message)
    except StorageError:
        db_session.rollback()
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    db_session.commit()
    return {"deleted": gone.files, "bytes": gone.bytes}


# -- Stored files and workspaces (`project_files`, `workspaces`) ---------------------------------------------------


def _tally(tally) -> dict:
    return {"files": tally.files, "bytes": tally.bytes}


@router.get("/projects/{project_id}/files")
def project_files_summary(project_id: uuid.UUID, actor: Me, db_session: Db):
    """What the project stores, by kind, against its quota (`krater files`). Team and admins only."""
    project = _project(db_session, actor, project_id)
    try:
        shown = project_files.summary(db_session, get_compute_store(), actor, project)
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    return {
        "quota_bytes": shown.quota_bytes,
        "total": _tally(shown.total),
        "inputs": _tally(shown.inputs),
        "images": _tally(shown.images),
        "other": _tally(shown.other),
        "workspaces": [
            {
                **_workspace_json(item.workspace, item.holder),
                "stored": _tally(item.stored),
            }
            for item in shown.workspaces
        ],
        "jobs": [
            {
                "id": str(item.job.id),
                "name": item.job.name,
                "kind": item.job.kind.value,
                "state": item.job.state.value,
                "areas": {area: _tally(t) for area, t in item.areas.items()},
            }
            for item in shown.jobs
        ],
    }


def _workspace_json(workspace, holder: ComputeJob | None) -> dict:
    return {
        **_workspace_ref(workspace),
        "created_at": _iso(workspace.created_at),
        "last_saved_at": _iso(workspace.last_saved_at),
        "files": workspace.files,
        "bytes": workspace.bytes,
        "holder": None if holder is None else {"id": str(holder.id), "name": holder.name, "state": holder.state.value},
    }


@router.get("/projects/{project_id}/workspaces")
def project_workspaces(project_id: uuid.UUID, actor: Me, db_session: Db):
    """The project's workspaces, newest save first, with the box using each. Team and admins only."""
    project = _project(db_session, actor, project_id)
    if not workspaces.can_see(actor, project):
        return _error(403, "Only the project's team and admins can use its workspaces.")
    held = workspaces.holders(db_session, project)
    return {
        "workspaces": [_workspace_json(ws, held.get(ws.id)) for ws in workspaces.list_workspaces(db_session, project)]
    }


def _workspace(session: Session, actor: Actor, project_id: uuid.UUID, workspace_id: uuid.UUID):
    project = _project(session, actor, project_id)
    return project, workspaces.get(session, actor, project, workspace_id)


@router.get("/projects/{project_id}/workspaces/{workspace_id}/files")
def workspace_files(project_id: uuid.UUID, workspace_id: uuid.UUID, actor: Me, db_session: Db):
    """Everything in a saved workspace (files, folders, symlinks, with modes and times), each file with a download
    URL that works for 15 minutes: `krater download --workspace` puts it back together."""
    try:
        _, workspace = _workspace(db_session, actor, project_id, workspace_id)
        shown, urls = workspaces.downloads(get_compute_store(), workspace)
    except StorageError:
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    return {
        "workspace": _workspace_json(workspace, workspaces.holder(db_session, workspace)),
        "has_manifest": shown.has_manifest,
        "entries": [
            {
                "path": e.path,
                "type": e.kind,
                "size_bytes": e.size_bytes,
                "mode": e.mode,
                "mtime_ns": e.mtime_ns,
                "target": e.target or None,
                "url": urls.get(e.path) if e.kind == "file" else None,
            }
            for e in shown.entries
        ],
    }


@router.delete("/projects/{project_id}/workspaces/{workspace_id}")
def delete_workspace(
    project_id: uuid.UUID, workspace_id: uuid.UUID, actor: Me, db_session: Db, reason: str | None = None
):
    """Delete a workspace and its stored files, unless a box uses it; an admin's `?reason=` deletes it anyway."""
    try:
        _, workspace = _workspace(db_session, actor, project_id, workspace_id)
        count = workspaces.delete(
            db_session, get_compute_store(), actor, workspace=workspace, now=datetime.now(UTC), reason=reason
        )
    except InvalidState as exc:
        db_session.rollback()
        return _error(409, exc.message)
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the reason.", fields=exc.errors)
    except StorageError:
        db_session.rollback()
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    db_session.commit()
    return {"deleted": count}


def _update_json(view: project_updates.UpdateView, names: dict) -> dict:
    update = view.update
    revision = update.revision
    return {
        "id": str(update.id),
        "author": names.get(update.author_id, "A former team member"),
        "created_at": update.created_at.isoformat(),
        "body": update.body,
        "links": update.links,
        "topup_cents": update.topup_cents,
        "topup_reason": update.topup_reason,
        "topup_outcome": revision.outcome.value if revision is not None else None,
        "ceiling_cents": update.ceiling_cents,
        "spent_cents": update.spent_cents,
        "percent_used": view.percent_used,
        "jobs_since": update.jobs_since,
    }


@router.get("/projects/{project_id}/updates")
def list_updates(
    project_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
):
    """The project's progress updates and top-up requests, newest first (`krater updates`)."""
    project = _project(db_session, actor, project_id)
    views = project_updates.list_for(db_session, actor, project)
    authors = list(db_session.scalars(sa.select(User).where(User.id.in_({v.update.author_id for v in views}))))
    names = people.names(weave_client, authors) if authors else {}
    return {
        "updates": [_update_json(view, names) for view in views],
        "can_post": project_updates.can_post(actor, project),
        "topup_url": f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/updates/new?topup=1",
    }


@router.post("/projects/{project_id}/updates", status_code=201)
def post_update(project_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    """Post a progress update (`krater update`). A top-up request is made on the web: it submits an amendment, which
    asks for the Submission Criteria box and the same checks as a submission."""
    project = _project(db_session, actor, project_id)
    if body is None or not isinstance(body.get("body"), str):
        return _error(400, 'Send a JSON object with the update as "body".')
    links = body.get("links", [])
    if not isinstance(links, list) or not all(isinstance(link, str) for link in links):
        return _error(400, 'Send "links" as a list of URLs.')
    try:
        update = project_updates.post(db_session, actor, project=project, body=body["body"], links=links)
    except InvalidState as exc:
        db_session.rollback()
        return _error(409, exc.message)
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the update.", fields=exc.errors)
    db_session.commit()
    try:
        slack_post_project_update.defer(update_id=str(update.id))
    except Exception:
        # The update is saved, so this isn't an error to the caller, who would post it twice. The periodic Slack
        # reconcile posts it.
        logger.warning("could not queue the Slack post of update %s", update.id, exc_info=True)
    return {"id": str(update.id), "url": f"{get_settings().base_url.rstrip('/')}/projects/{project.id}#updates"}


_ACTIONS = {
    "cancel": compute_jobs.cancel_job,
    "end": compute_jobs.end_box,
    "stop": compute_jobs.stop_box,
    "resume": compute_jobs.resume_box,
    "move": compute_jobs.move_box,
    "stay": job_moves.stop,
    "end-shell": job_shell.end_shell,
}


@router.post("/jobs/{job_id}/limits")
def job_limits(job_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    """Change an unfinished job's `max_runtime_minutes` and `max_spend_cents` (null removes the cap); a field left
    out stays as it is. An admin who isn't on the team gives a `reason`."""
    job = _job(db_session, actor, job_id)
    if body is None:
        return _error(400, "Send a JSON object.")
    try:
        runtime = _int(body, "max_runtime_minutes", None)
        spend = _int(body, "max_spend_cents", None) if "max_spend_cents" in body else compute_jobs.UNCHANGED
        reason = _reason(body)
        changed = compute_jobs.change_limits(
            db_session,
            actor,
            job=job,
            now=datetime.now(UTC),
            max_runtime_minutes=runtime,
            max_spend_cents=spend,
            reason=reason,
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the limits.", fields=exc.errors)
    except NotAllowed as exc:
        db_session.rollback()
        return _error(403, exc.message)
    except (InvalidState, DomainError) as exc:
        db_session.rollback()
        return _error(409, exc.message)
    db_session.commit()
    if changed:
        after_override(job, actor, "limits", reason=reason, changed="; ".join(changed))
    return {**_job_json(job), "changed": changed}


def _reason(body: dict | None) -> str:
    reason = (body or {}).get("reason") or ""
    if not isinstance(reason, str):
        raise ValidationFailed({"reason": "Give the reason as a string."})
    return reason


@router.post("/jobs/{job_id}/shell", status_code=201)
def open_shell(job_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    """Open a shell in a running job (`krater.compute.job_shell`), on `machine` of a job on several, with a `reason`
    when an admin does it in a team's job. The answer's `ticket` works once, for two minutes, at `/shell/v1/connect`."""
    job = _job(db_session, actor, job_id)
    if body is None:
        return _error(400, "Send a JSON object.")
    try:
        opened = job_shell.open_shell(
            db_session, actor, job, number=_int(body, "machine", None), reason=_reason(body), now=datetime.now(UTC)
        )
    except NotAllowed as exc:
        db_session.rollback()
        job_shell.refused(db_session, actor, db_session.get(ComputeJob, job_id))
        db_session.commit()
        return _error(403, exc.message)
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "; ".join(exc.errors.values()), fields=exc.errors)
    except (InvalidState, DomainError) as exc:
        db_session.rollback()
        return _error(409, exc.message)
    row = opened.row
    answer = {
        "session": str(row.id),
        "ticket": opened.ticket,
        "host_key": opened.host_key,
        "machine": row.job.cluster_number,
        "machines": row.job.machines,
        "as_admin": row.as_admin,
        "ends_at": _iso(row.ends_at),
        "minutes": round((row.ends_at - row.created_at).total_seconds() / 60),
        "idle_minutes": row.idle_seconds // 60,
        "fingerprints": row.key_fingerprints,
    }
    db_session.commit()
    if row.as_admin:
        after_override(job, actor, "shell", reason=row.reason)
    return JSONResponse(answer, status_code=201, headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/copy", status_code=201)
def copy_job(
    job_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    registry: Annotated[Registry, Depends(get_registry)],
    body: ApiBody,
):
    """An admin's changed copy of a team's job (`krater.services.job_copies`), with a `reason`. A field left out stays
    as it is. Answers with the copy."""
    job = _job(db_session, actor, job_id)
    if body is None:
        return _error(400, "Send a JSON object.")
    try:
        command, reason = body.get("command"), _reason(body)
        if not isinstance(command, str | None):
            raise ValidationFailed({"command": "Give the command as one string."})
        changes = job_copies.Changes(
            machines=_int(body, "machines", None),
            disk_gb=_int(body, "disk_gb", None),
            max_runtime_minutes=_int(body, "max_runtime_minutes", None),
            command=command,
            machine_commands=_machine_commands(body) if body.get("machine_commands") is not None else None,
            from_checkpoints=body.get("from_checkpoints") is True,
        )
        copied = job_copies.copy(
            db_session,
            actor,
            job=job,
            changes=changes,
            reason=reason,
            cap_cents=hourly_cap_cents(job.project, get_settings()),
            now=datetime.now(UTC),
            weave_client=weave_client,
            confirm_restart=body.get("confirm_restart") is True,
            confirm_transfer_cost=body.get("confirm_transfer_cost") is True,
            store=get_compute_store() if job_copies.needs_store(job, changes) else None,
            registry=registry,
        )
    except job_copies.RestartRequired as exc:
        db_session.rollback()
        return _error(409, exc.message, confirm="confirm_restart")
    except ConfirmationRequired as exc:
        db_session.rollback()
        return _error(409, exc.message, confirm="confirm_transfer_cost")
    except StorageError:
        db_session.rollback()
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the copy's fields.", fields=exc.errors)
    except NotAllowed as exc:
        db_session.rollback()
        return _error(403, exc.message)
    except (InvalidState, DomainError) as exc:
        db_session.rollback()
        return _error(409, exc.message)
    summary = copied.summary
    db_session.commit()
    after_copy(copied.job, actor, reason=reason.strip(), what=summary)
    fit = _fit_json(getattr(copied.job, "machine_fit", None))
    return {**_job_json(copied.job), "copy_of": str(job_id), "summary": summary, "fit": fit}


@router.post("/jobs/{job_id}/{action}")
def job_action(
    job_id: uuid.UUID,
    action: str,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    body: ApiBody,
):
    """The body is for an admin who isn't on the team, who gives a `reason`, and for the move of a running job
    (`krater.services.job_moves`): `wait`, `confirm_loss` and, from an admin, `machine`. `stay` stops that move."""
    if action not in _ACTIONS:
        return _error(404, f"No action {action!r}.")
    job = _job(db_session, actor, job_id)
    try:
        # Resuming starts paying for the GPU again, so it checks the team's verification in Weave.
        extra = {"weave_client": weave_client} if action == "resume" else {}
        reason = _reason(body)
        service = _ACTIONS[action]
        if action == "move" and job.kind is ComputeJobKind.JOB:
            service, body = job_moves.move, body or {}
            if not isinstance(body.get("machine"), str | None):
                raise ValidationFailed({"machine": "Give the machine as a string."})
            extra = {
                "files": job_moves.stored_files(get_compute_store(), actor, job),
                "wait": body.get("wait") is True,
                "machine": body.get("machine"),
                "confirm_loss": body.get("confirm_loss") is True,
            }
        service(db_session, actor, job=job, now=datetime.now(UTC), reason=reason, **extra)
    except ConfirmationRequired as exc:
        db_session.rollback()
        return _error(409, exc.message, confirm="confirm_loss")
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, " ".join(exc.errors.values()), fields=exc.errors)
    except NotAllowed as exc:
        db_session.rollback()
        return _error(403, exc.message)
    except (InvalidState, DomainError) as exc:
        db_session.rollback()
        return _error(409, exc.message)
    db_session.commit()
    if action != "end-shell" or reason:  # an admin's own shell needs no reason
        after_override(job, actor, action, reason=reason)
    if action in ("move", "stay") and job.provider == "partner":
        kick_compute()
    return _job_json(job)


def _definition_json(definition) -> dict:
    ready = [build for build in definition.builds if build.ready]
    return {
        "id": str(definition.id),
        "version": definition.version,
        "state": definition.state,
        "sha256": definition.content_sha256,
        "reason": definition.reason,
        "submitted_at": _iso(definition.created_at),
        "built": bool(ready),
        "building": (auto_build.on() and definition.build_wanted_at is not None)
        or any(build.open for build in definition.builds),
        "built_bytes": ready[0].sif_bytes if ready else None,
    }


def _definitions_on() -> None:
    if not definition_files.enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Definition files are off on this Krater.")


@router.get("/projects/{project_id}/definitions", dependencies=[Depends(_definitions_on)])
def list_definitions(project_id: uuid.UUID, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    return {"definitions": [_definition_json(each) for each in definition_files.for_project(db_session, project)]}


@router.post("/projects/{project_id}/definitions", status_code=201, dependencies=[Depends(_definitions_on)])
def submit_definition(project_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    content, note = (body or {}).get("content"), (body or {}).get("note") or ""
    if not isinstance(content, str) or not isinstance(note, str):
        return _error(400, 'Send {"content": "...", "note": "..."}.')
    try:
        definition = definition_files.submit(
            db_session, actor, project=project, content=content, note=note, now=datetime.now(UTC)
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the definition file.", fields=exc.errors)
    except InvalidState as exc:
        db_session.rollback()
        return _error(409, exc.message)
    db_session.commit()
    url = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/definitions/{definition.id}"
    return {**_definition_json(definition), "url": url}


# -- SIFs that the team uploads (`krater.compute.sif_upload`) -------------------------------------------------------


def _sif_refused(session: Session, exc: DomainError | StorageError) -> JSONResponse:
    session.rollback()
    if isinstance(exc, StorageError):
        return _error(503, "Krater's storage didn't answer; try again in a minute.")
    if isinstance(exc, ValidationFailed):
        return _error(422, "Check the upload.", fields=exc.errors)
    return _error(403 if isinstance(exc, NotAllowed) else 409, exc.message)


@router.get("/projects/{project_id}/sifs")
def list_sifs(project_id: uuid.UUID, actor: Me, db_session: Db):
    """The project's uploaded SIFs, and why it can't use any now (`off`, null when it can)."""
    project = _project(db_session, actor, project_id)
    return {
        "off": sif_upload.why_off(db_session, project.id, get_settings()),
        "sifs": [sifs.upload_json(each) for each in sif_upload.for_project(db_session, project)],
    }


@router.post("/projects/{project_id}/sifs", status_code=201)
def begin_sif_upload(project_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    """Start an upload of `size` bytes as `name`: a presigned PUT address for each part of `part_bytes`."""
    project = _project(db_session, actor, project_id)
    name, size = (body or {}).get("name"), (body or {}).get("size")
    if not isinstance(name, str) or not isinstance(size, int) or isinstance(size, bool):
        return _error(400, "Send a JSON object with name and size.")
    try:
        begun = sif_upload.begin(
            db_session,
            actor,
            project=project,
            name=name,
            size=size,
            store=get_job_image_store(),
            files=get_compute_store(),
            room=room_for(get_settings()),
            now=datetime.now(UTC),
        )
    except (DomainError, StorageError) as exc:
        return _sif_refused(db_session, exc)
    return sifs.begun_json(begun)


@router.get("/projects/{project_id}/sifs/{sif_id}")
def show_sif(project_id: uuid.UUID, sif_id: uuid.UUID, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    return sifs.upload_json(sif_upload.get(db_session, project, sif_id))


@router.post("/projects/{project_id}/sifs/{sif_id}/complete")
def complete_sif_upload(project_id: uuid.UUID, sif_id: uuid.UUID, body: ApiBody, actor: Me, db_session: Db):
    """Every part is sent: their `etags`, in order, and optionally the file's `sha256`, for Krater to compare."""
    project = _project(db_session, actor, project_id)
    upload = sif_upload.get(db_session, project, sif_id)
    body = body or {}
    try:
        sif_upload.complete(
            db_session,
            actor,
            upload=upload,
            etags=body.get("etags"),
            said_sha256=body.get("sha256"),
            store=get_job_image_store(),
            now=datetime.now(UTC),
        )
    except (DomainError, StorageError) as exc:
        return _sif_refused(db_session, exc)
    db_session.commit()
    return sifs.upload_json(upload)


@router.delete("/projects/{project_id}/sifs/{sif_id}")
def delete_sif(
    project_id: uuid.UUID,
    sif_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    unfinished: bool = False,
    reason: str | None = None,
):
    """Delete it. With `unfinished=true` only if it isn't complete, for a client that gave up; the answer says what it
    is now. An admin's `?reason=` deletes it even while a job uses it."""
    project = _project(db_session, actor, project_id)
    upload = sif_upload.get(db_session, project, sif_id)
    try:
        sif_upload.delete(db_session, actor, upload=upload, now=datetime.now(UTC), unfinished=unfinished, reason=reason)
    except DomainError as exc:
        return _sif_refused(db_session, exc)
    db_session.commit()
    return sifs.upload_json(upload) if unfinished else {"ok": True}


def _wish_json(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "requested_at": _iso(row["requested_at"])}


@router.get("/projects/{project_id}/models")
def list_models(project_id: uuid.UUID, actor: Me, db_session: Db):
    """The models that the team asked Krater to fetch ahead of its jobs, newest first."""
    project = _project(db_session, actor, project_id)
    return {"models": [_wish_json(row) for row in model_requests.listed(db_session, project, now=datetime.now(UTC))]}


@router.post("/projects/{project_id}/models", status_code=201)
def fetch_model(
    project_id: uuid.UUID,
    actor: Me,
    db_session: Db,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    body: ApiBody,
):
    project = _project(db_session, actor, project_id)
    name, now = body.get("model") if body is not None else None, datetime.now(UTC)
    if not isinstance(name, str):
        return _error(400, 'Send {"model": "owner/name"}.')
    try:
        wish = model_requests.request(
            db_session,
            actor,
            project=project,
            name=name,
            store=get_compute_store(),
            weave_client=weave_client,
            now=now,
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the model's name.", fields=exc.errors)
    except NotAllowed as exc:
        db_session.rollback()
        return _error(403, exc.message)
    except InvalidState as exc:
        db_session.rollback()
        return _error(409, exc.message)
    said = _wish_json(model_requests.shown(wish, now=now))
    db_session.commit()
    if said["state"] != "ready":
        kick_model_fetch()
    return said


@router.delete("/projects/{project_id}/models/{request_id}")
def cancel_model(project_id: uuid.UUID, request_id: uuid.UUID, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    try:
        wish = model_requests.cancel(db_session, actor, project=project, request_id=request_id, now=datetime.now(UTC))
    except NotAllowed as exc:
        db_session.rollback()
        return _error(403, exc.message)
    except NotFound as exc:
        db_session.rollback()
        return _error(404, exc.message)
    db_session.commit()
    return {"cancelled": wish.name}


@router.get("/projects/{project_id}/secrets")
def list_secrets(project_id: uuid.UUID, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    return {
        "enabled": project_secrets.enabled(get_settings()),
        "secrets": [
            {"name": s.name, "updated_at": _iso(s.updated_at)}
            for s in project_secrets.list_secrets(db_session, project)
        ],
    }


@router.put("/projects/{project_id}/secrets/{name}")
def set_secret(project_id: uuid.UUID, name: str, body: ApiBody, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    value = body.get("value") if body is not None else None
    if not isinstance(value, str):
        return _error(400, 'Send {"value": "..."}.')
    try:
        secret = project_secrets.set_secret(
            db_session, actor, project=project, name=name, value=value, settings=get_settings()
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _error(422, "Check the secret.", fields=exc.errors)
    except InvalidState as exc:
        db_session.rollback()
        return _error(409, exc.message)
    db_session.commit()
    return {"name": secret.name, "updated_at": _iso(secret.updated_at)}


@router.delete("/projects/{project_id}/secrets/{name}")
def delete_secret(project_id: uuid.UUID, name: str, actor: Me, db_session: Db):
    project = _project(db_session, actor, project_id)
    project_secrets.delete_secret(db_session, actor, project=project, name=name)
    db_session.commit()
    return {"deleted": name}


@router.get("/prices")
def prices(actor: Me, db_session: Db):
    """The newest sample of every GPU model Krater tracks (`sampled_at`: Krater's hourly check, not live): what a full
    hour cost then (32 GB disk included)."""
    del actor
    return {
        "prices": [
            {
                "gpu": s.gpu_name,
                "rental": s.rental_type,
                "sampled_at": _iso(s.sampled_at),
                "offers": s.offer_count,
                "min_usd_per_hour": _rate(s.min_microusd),
                "median_usd_per_hour": _rate(s.median_microusd),
            }
            for s in price_history.latest(db_session)
        ]
    }


__all__ = ["CLI_SCOPES", "OOB_REDIRECT_URI", "api_actor", "router"]
