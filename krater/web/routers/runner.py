"""The runner's API: `/runner/v1/...`, called by the runner on a rented machine, never by a browser.

Authenticated by the instance's token in `Authorization: Bearer` (never a query string), with no session and no
CSRF token. Answers JSON. The runner binary itself is public (`GET /runner/v1/krater-runner`): it holds no secret,
and the bootstrap script checks its sha256 before running it. See `krater.compute.runner_api`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session

from krater.compute import clusters, job_shell, metrics, model_parts, moves, runner_api
from krater.compute.launch import runner_sha256
from krater.config import Settings, get_settings
from krater.db import get_session
from krater.models import ComputeInstance
from krater.partner.model_sharing import machine_of, shares
from krater.partner.model_sharing import source as source_of
from krater.services import compute_settings, job_models
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.storage import StorageError, get_compute_store
from krater.worker.app import kick_compute

router = APIRouter(prefix="/runner/v1", include_in_schema=False)


def _now() -> datetime:
    return datetime.now(UTC)


def _token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _deny(exc: NotAllowed) -> JSONResponse:
    return JSONResponse({"error": exc.message}, status_code=403)


async def _body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (ValueError, RecursionError):  # the second for one that is too deep
        data = None
    return data if isinstance(data, dict) else {}


# The JSON body, for the routers `builds` and `partner_agent` too.
# Read on the event loop. Handlers taking it are plain `def`, so FastAPI runs them in its threadpool:
# their database and storage calls block, and one upload's quota check listed a 41,980-file project for 16.6 s
# (production, 2026-12-14). Run on the event loop, that froze every request to the web process, /healthz included.
JsonBody = Annotated[dict[str, Any], Depends(_body)]


def _instance(request: Request, db_session: Session) -> ComputeInstance:
    return runner_api.authenticate(db_session, _token(request))


@router.get("/krater-runner")
def download_runner(settings: Annotated[Settings, Depends(get_settings)]):
    path = Path(settings.compute_runner_binary_path)
    if not path.is_file():
        return JSONResponse({"error": "The runner isn't built on this server."}, status_code=404)
    return FileResponse(path, media_type="application/octet-stream", filename="krater-runner")


@router.get("/agent")
def agent_release(settings: Annotated[Settings, Depends(get_settings)]):
    """Which agent the program above is, for partner machines that update themselves. As public as the program."""
    path = Path(settings.compute_runner_binary_path)
    sha256 = runner_sha256(str(path))
    try:
        release = json.loads((path.parent / "agent.json").read_text())
        answer = {"version": release["version"], "sha256": sha256, "setup_sha256": release["setup_sha256"]}
    except (OSError, ValueError, KeyError, TypeError):
        sha256 = None
    if sha256 is None:
        return JSONResponse({"error": "The agent isn't built on this server."}, status_code=404)
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


@router.post("/start")
def start(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    body: JsonBody,
):
    try:
        info = runner_api.start(db_session, _instance(request, db_session), body, now=_now(), settings=settings)
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    return info.wire()


@router.post("/heartbeat")
def heartbeat(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    try:
        reply = runner_api.heartbeat(db_session, _instance(request, db_session), body, now=_now())
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    answer: dict = {"stop": reply.stop, "sync": reply.sync}
    if reply.ssh_keys is not None:
        answer["ssh_keys"] = list(reply.ssh_keys)
    if reply.cluster is not None:
        answer["cluster"] = reply.cluster
    if reply.limit is not None:
        answer["limit"] = reply.limit
    if reply.shell is not None:
        answer["shell"] = reply.shell
    return answer


@router.post("/cluster/join")
def cluster_join(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    """A machine of a cluster job is ready to start with the others (`krater.compute.clusters`)."""
    return _together(request, db_session, body, clusters.join)


@router.post("/cluster/fetch-failed")
def cluster_fetch_failed(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    """A checkpoint couldn't be had from the machine that has the copy."""
    return _together(request, db_session, body, clusters.fetch_failed)


@router.post("/cluster/ended")
def cluster_command_ended(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    return _together(request, db_session, body, clusters.command_ended)


@router.post("/shell/ended")
def shell_ended(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    """A shell session on this machine ended (`krater.compute.job_shell`)."""

    def _ended(session: Session, instance: ComputeInstance, body: dict[str, Any], *, now: datetime) -> dict:
        job_shell.ended(session, instance, body, now=now)
        return {"ok": True}

    return _together(request, db_session, body, _ended)


def _together(request: Request, db_session: Session, body: dict[str, Any], call):
    try:
        answer = call(db_session, _instance(request, db_session), body, now=_now())
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    except InvalidState as exc:
        db_session.rollback()
        return JSONResponse({"error": exc.message}, status_code=422)
    except ValidationFailed as exc:
        db_session.rollback()
        return JSONResponse({"error": exc.message, "fields": exc.errors}, status_code=422)
    db_session.commit()
    return answer


@router.post("/metrics")
def report_metrics(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    """Minutes of the machine's resource use (`krater.compute.metrics`). A resent record is stored once, so the runner
    may send a batch again whenever it isn't sure Krater got it."""
    try:
        stored = metrics.record(db_session, _instance(request, db_session), body, now=_now())
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    except ValidationFailed as exc:
        db_session.rollback()
        return JSONResponse({"error": exc.message, "fields": exc.errors}, status_code=422)
    db_session.commit()
    return {"stored": stored}


@router.post("/synced")
def synced(request: Request, db_session: Annotated[Session, Depends(get_session)]):
    try:
        instance = _instance(request, db_session)
        runner_api.synced(db_session, instance, now=_now())
        moving = moves.asked(instance)
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    if moving:
        kick_compute()  # what the job writes from now on is lost when it leaves
    return {"ok": True}


@router.post("/workspace/saved")
def workspace_saved(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    try:
        runner_api.workspace_saved(db_session, _instance(request, db_session), body, now=_now())
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    return {"ok": True}


@router.post("/workspace/save-failed")
def workspace_save_failed(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    try:
        runner_api.workspace_save_failed(db_session, _instance(request, db_session), body, now=_now())
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    return {"ok": True}


@router.post("/shared-full")
def shared_full(request: Request, db_session: Annotated[Session, Depends(get_session)]):
    """The project's shared folder on the machine was over its limit, so the job was stopped there. `end` says why the
    job ends for that, or is null: it goes on elsewhere."""
    try:
        why = runner_api.shared_full(db_session, _instance(request, db_session), now=_now())
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    return {"end": why}


@router.post("/exit")
def report_exit(request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    code = body.get("exit_code")
    if not isinstance(code, int) or isinstance(code, bool):
        return JSONResponse({"error": "exit_code must be an integer"}, status_code=422)
    try:
        instance = _instance(request, db_session)
        files = runner_api.exit_files(get_compute_store, instance, body)
        job = runner_api.report_exit(
            db_session,
            instance,
            code,
            now=_now(),
            smoke_stopped=body.get("smoke_stopped") is True,
            setup_error=body["setup_error"] if isinstance(body.get("setup_error"), str) else None,
            limit_stopped=body.get("limit_stopped") is True,
            saved=body.get("saved") is not False,
            files=files,
        )
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    db_session.commit()
    return {"state": job.state.value}


@router.post("/model")
def model_files(request: Request, db_session: Annotated[Session, Depends(get_session)]):
    """Where the files of the job's model are, for an hour (`krater.services.job_models`), and whether the machines of
    its site pass them on to each other."""

    def answer(instance: ComputeInstance) -> dict[str, Any]:
        links = job_models.for_runner(get_compute_store(), instance)
        machine = machine_of(db_session, instance)
        model = instance.job.model
        return {**links, "shares": shares(db_session, machine, model), "public": model.repo is not None}

    return _files(request, db_session, answer, storage_only=True)


@router.post("/model/parts")
def model_parts_of(request: Request, body: JsonBody, db_session: Annotated[Session, Depends(get_session)]):
    """The parts of one file of the job's model that are stored so far (`krater.compute.model_parts`)."""

    def answer(instance: ComputeInstance) -> dict[str, Any]:
        model = instance.job.model if instance.job is not None else None
        return model_parts.answer(db_session, get_compute_store(), model, body)

    return _files(request, db_session, answer)


@router.post("/model/source")
def model_source(request: Request, body: JsonBody, db_session: Annotated[Session, Depends(get_session)]):
    """Where the machine gets a file of its job's model from: another machine of the site, or storage."""
    try:
        instance = _instance(request, db_session)
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    machine = machine_of(db_session, instance)
    model = instance.job.model if instance.job is not None else None
    answer = source_of(db_session, machine, model, body, now=_now())
    db_session.commit()
    return answer


@router.post("/files/{area}/list")
def list_files(area: str, request: Request, db_session: Annotated[Session, Depends(get_session)]):
    return _files(
        request,
        db_session,
        lambda instance: {"files": runner_api.list_files(get_compute_store(), instance, area)},
        storage_only=True,
    )


@router.post("/files/{area}/upload")
def begin_upload(area: str, request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    size = body.get("size")
    if not isinstance(size, int) or isinstance(size, bool):
        return JSONResponse({"error": "size must be an integer"}, status_code=422)

    def _begin(instance: ComputeInstance) -> dict:
        return runner_api.begin_upload(
            db_session,
            get_compute_store(),
            instance,
            area,
            str(body.get("name", "")),
            size,
            quota_bytes=compute_settings.effective_policy(db_session, instance.job.project).storage_quota_gb * 1024**3,
            now=_now(),
        )

    return _files(request, db_session, _begin)


@router.post("/files/{area}/upload-batch")
def begin_uploads(area: str, request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):

    def _begin(instance: ComputeInstance) -> dict:
        uploads = runner_api.begin_uploads(
            db_session,
            get_compute_store(),
            instance,
            area,
            body.get("files"),
            quota_bytes=compute_settings.effective_policy(db_session, instance.job.project).storage_quota_gb * 1024**3,
            now=_now(),
        )
        return {"uploads": uploads}

    return _files(request, db_session, _begin)


@router.post("/files/{area}/complete")
def complete_upload(area: str, request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    etags = body.get("etags") if isinstance(body.get("etags"), list) else []

    def _complete(instance: ComputeInstance) -> dict:
        runner_api.complete_upload(
            get_compute_store(), instance, area, str(body.get("name", "")), str(body.get("upload_id", "")), etags
        )
        return {"ok": True}

    return _files(request, db_session, _complete, storage_only=True)


@router.post("/files/{area}/delete")
def delete_files(area: str, request: Request, db_session: Annotated[Session, Depends(get_session)], body: JsonBody):
    return _files(
        request,
        db_session,
        lambda instance: {"deleted": runner_api.delete_files(get_compute_store(), instance, area, body.get("names"))},
        storage_only=True,
    )


def _files(request: Request, db_session: Session, action, *, storage_only: bool = False):
    """`storage_only`: `action` only reads the instance and its job, and then waits for storage. It does so without a
    database connection, which other requests need meanwhile."""
    try:
        instance = _instance(request, db_session)
        if storage_only and instance.job is not None:  # loads the job
            db_session.commit()
        return action(instance)
    except NotAllowed as exc:
        db_session.rollback()
        return _deny(exc)
    except ValidationFailed as exc:
        db_session.rollback()  # lets go of the project's row lock an upload took
        return JSONResponse({"error": exc.message, "fields": exc.errors}, status_code=422)
    except StorageError:
        db_session.rollback()
        return JSONResponse({"error": "Storage is unavailable; try again."}, status_code=503)


__all__ = ["router"]
