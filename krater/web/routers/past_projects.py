"""Projects from before Krater, for the public gallery: `/past-projects` (a member's own, by invitation),
`/past-projects/{id}` (its form, preview and images, for whoever added it and admins) and `/admin/gallery` (every entry
and the invitations). `krater.services.past_projects` owns the rules and the audit events."""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.models import PastProject
from krater.services import past_projects, people, screenshots, site_settings
from krater.services import projects as project_service
from krater.services.actor import Actor
from krater.services.errors import InvalidState, ValidationFailed
from krater.services.past_projects import Content
from krater.storage import ObjectStore, get_object_store
from krater.weave import WeaveClient, get_weave_client
from krater.web.csrf import verify_csrf_token
from krater.web.deps import fresh_actor, require_admin
from krater.web.flash import flash
from krater.web.forms import PostedForm, parse_tags
from krater.web.routers.gallery import primary_image_url
from krater.web.templates import templates
from krater.worker.app import slack_past_project

logger = logging.getLogger(__name__)

router = APIRouter()

Db = Annotated[Session, Depends(get_session)]
Admin = Annotated[Actor, Depends(require_admin)]
Member = Annotated[Actor, Depends(fresh_actor)]
Store = Annotated[ObjectStore, Depends(get_object_store)]
Weave = Annotated[WeaveClient, Depends(get_weave_client)]

_FIELDS = (
    "title",
    "summary",
    "write_up",
    "demo_url",
    "repo_url",
    "tags",
    "finished_on",
    "credit_subs",
    "credit_names",
    "names_confirmed",
)


def _values(content: Content) -> dict[str, str]:
    """`content` as the form's text."""
    return {
        "title": content.title,
        "summary": content.summary,
        "write_up": content.write_up,
        "demo_url": content.demo_url or "",
        "repo_url": content.repo_url or "",
        "tags": ", ".join(content.tags),
        "finished_on": content.finished_on.strftime("%Y-%m") if content.finished_on else "",
        "credit_subs": "\n".join(content.credit_subs),
        "credit_names": "\n".join(content.credit_names),
        "names_confirmed": "yes" if content.names_confirmed else "",
    }


def _posted(form) -> dict[str, str]:
    return {key: str(form.get(key, "")) for key in _FIELDS}


def _parse(values: dict[str, str]) -> tuple[Content, dict[str, str]]:
    """The posted text as `Content`, and what couldn't be read."""
    errors: dict[str, str] = {}
    finished_on = None
    if month := values["finished_on"].strip():
        try:
            finished_on = date.fromisoformat(f"{month}-01")
        except ValueError:
            errors["finished_on"] = "Give the year and month, like 2026-05."
    content = Content(
        title=values["title"],
        summary=values["summary"],
        write_up=values["write_up"],
        demo_url=values["demo_url"],
        repo_url=values["repo_url"],
        tags=tuple(parse_tags(values["tags"])),
        finished_on=finished_on,
        credit_subs=tuple(values["credit_subs"].replace(",", "\n").splitlines()),
        credit_names=tuple(values["credit_names"].splitlines()),
        names_confirmed=bool(values["names_confirmed"]),
    )
    return content, errors


def _image_entry(store: ObjectStore, past: PastProject, key: str) -> dict[str, str]:
    return {"key": key, "url": store.presign_download(key), "path": past_projects.image_path(past, key)}


def _form_page(
    request: Request,
    db_session: Session,
    store: ObjectStore,
    actor: Actor,
    past: PastProject,
    *,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
):
    context = {
        "past": past,
        "state": past_projects.state(past),
        "is_admin": actor.is_admin,
        "is_owner": past.created_by_id == actor.user.id,
        "may_edit": past_projects.may_edit(actor, past),
        "invited": past_projects.is_invited(db_session, actor),
        "values": values or _values(past_projects.content(past)),
        "errors": errors or {},
        "unsaved": bool(errors),
        "version": past_projects.version(past),
        "primary_image": next((_image_entry(store, past, key) for key in past.screenshot_keys), None),
        "inline_images": [_image_entry(store, past, key) for key in past.image_keys],
        "max_inline_images": screenshots.MAX_INLINE_IMAGES,
        "summary_max": project_service.SUMMARY_MAX_CHARS,
    }
    return templates.TemplateResponse(request, "past_projects/edit.html", context, status_code=422 if errors else 200)


def _edit_url(past_id: uuid.UUID) -> str:
    return f"/past-projects/{past_id}"


def _tell(kind: str, target: uuid.UUID) -> None:
    """Queue the Slack message about it. Never fails the caller: what it's about is saved, and the pages show it."""
    try:
        slack_past_project.defer(kind=kind, target_id=str(target))
    except Exception:
        logger.warning("could not queue the Slack message about past project %s (%s)", target, kind, exc_info=True)


def _admin_page(
    request: Request, db_session: Session, weave_client: WeaveClient, actor: Actor, *, status_code: int = 200, **posted
):
    entries = past_projects.list_all(db_session, actor)
    return templates.TemplateResponse(
        request,
        "admin/gallery.html",
        {
            "entries": [(past, past_projects.state(past)) for past in entries],
            "names": people.names(weave_client, {past.created_by for past in entries}),
            "invites": [
                (row, people.lookup(weave_client, row.weave_sub).label)
                for row in past_projects.invites(db_session, actor)
            ],
            "title": "",
            "patchwork_id": "",
            "errors": {},
            **posted,
        },
        status_code=status_code,
    )


@router.get("/admin/gallery")
def past_projects_admin(request: Request, db_session: Db, actor: Admin, weave_client: Weave):
    return _admin_page(request, db_session, weave_client, actor)


@router.post("/admin/gallery/invites", dependencies=[Depends(verify_csrf_token)])
def invite_past_participant(
    request: Request, db_session: Db, actor: Admin, weave_client: Weave, patchwork_id: Annotated[str, Form()] = ""
):
    try:
        row = past_projects.invite(db_session, actor, sub=patchwork_id, weave_client=weave_client)
    except ValidationFailed as exc:
        db_session.rollback()
        return _admin_page(
            request, db_session, weave_client, actor, status_code=422, patchwork_id=patchwork_id, errors=exc.errors
        )
    db_session.commit()
    _tell("invited", row.id)
    flash(request, f"Invited {people.lookup(weave_client, row.weave_sub).label}.", "success")
    return RedirectResponse("/admin/gallery#invitations", status_code=303)


@router.post("/admin/gallery/invites/{invite_id}/withdraw", dependencies=[Depends(verify_csrf_token)])
def withdraw_past_invite(request: Request, invite_id: uuid.UUID, db_session: Db, actor: Admin):
    past_projects.withdraw_invite(db_session, actor, invite_id=invite_id)
    db_session.commit()
    flash(request, "Invitation withdrawn. What they already added stays.", "success")
    return RedirectResponse("/admin/gallery#invitations", status_code=303)


def _own_page(request: Request, db_session: Session, actor: Actor, *, status_code: int = 200, **posted):
    return templates.TemplateResponse(
        request,
        "past_projects/index.html",
        {
            "entries": [(past, past_projects.state(past)) for past in past_projects.list_own(db_session, actor)],
            "invited": past_projects.is_invited(db_session, actor),
            "title": "",
            "errors": {},
            **posted,
        },
        status_code=status_code,
    )


@router.get("/past-projects")
def own_past_projects(request: Request, db_session: Db, actor: Member):
    return _own_page(request, db_session, actor)


@router.post("/past-projects", dependencies=[Depends(verify_csrf_token)])
def create_past_project(
    request: Request, db_session: Db, actor: Member, weave_client: Weave, title: Annotated[str, Form()] = ""
):
    try:
        past = past_projects.create(db_session, actor, title=title)
    except ValidationFailed as exc:
        db_session.rollback()
        if actor.is_admin:
            return _admin_page(
                request, db_session, weave_client, actor, status_code=422, title=title, errors=exc.errors
            )
        return _own_page(request, db_session, actor, status_code=422, title=title, errors=exc.errors)
    db_session.commit()
    return RedirectResponse(_edit_url(past.id), status_code=303)


@router.get("/past-projects/{past_id}")
def edit_past_project(request: Request, past_id: uuid.UUID, db_session: Db, actor: Member, store: Store):
    return _form_page(request, db_session, store, actor, past_projects.get(db_session, actor, past_id))


@router.post("/past-projects/{past_id}", dependencies=[Depends(verify_csrf_token)])
def save_past_project(
    request: Request,
    past_id: uuid.UUID,
    db_session: Db,
    actor: Member,
    store: Store,
    weave_client: Weave,
    form: PostedForm,
):
    values = _posted(form)
    action = form.get("form_action")
    publish, submit = action == "publish", action == "submit"
    new, errors = _parse(values)
    past = past_projects.get(db_session, actor, past_id, lock=True)
    was, owner_id = past_projects.state(past), past.created_by_id
    try:
        past_projects.save(
            db_session,
            actor,
            past=past,
            new=new,
            weave_client=weave_client,
            expected_version=str(form.get("draft_version") or "") or None,
            submit=submit,
            publish=publish,
        )
    except ValidationFailed as exc:
        errors = exc.errors | errors
    except InvalidState as exc:
        errors["version"] = exc.message
    if errors:
        db_session.rollback()
        past = past_projects.get(db_session, actor, past_id)
        return _form_page(request, db_session, store, actor, past, values=values, errors=errors)
    db_session.commit()
    if publish and was != "published":
        if owner_id != actor.user.id:
            _tell("published", past_id)
        flash(request, "Published. It's in the gallery now.", "success")
        return RedirectResponse(f"/gallery/{past_id}", status_code=303)
    if submit and was in ("draft", "changes_requested"):
        _tell("submitted", past_id)
        flash(request, "Submitted. An admin reads it next, and it goes in the gallery once they publish it.", "success")
    else:
        flash(request, "Saved. The gallery shows it now." if was == "published" else "Saved.", "success")
    return RedirectResponse(_edit_url(past_id), status_code=303)


@router.post("/past-projects/{past_id}/take-back", dependencies=[Depends(verify_csrf_token)])
def take_back_past_project(request: Request, past_id: uuid.UUID, db_session: Db, actor: Member):
    past = past_projects.get(db_session, actor, past_id, lock=True)
    try:
        past_projects.take_back(db_session, actor, past=past)
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        flash(request, "It's yours to change again. Submit it when it's ready.", "success")
    return RedirectResponse(_edit_url(past_id), status_code=303)


@router.post("/past-projects/{past_id}/send-back", dependencies=[Depends(verify_csrf_token)])
def send_back_past_project(
    request: Request, past_id: uuid.UUID, db_session: Db, actor: Member, note: Annotated[str, Form()] = ""
):
    past = past_projects.get(db_session, actor, past_id, lock=True)
    try:
        past_projects.send_back(db_session, actor, past=past, note=note)
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        flash(request, " ".join(exc.errors.values()) if isinstance(exc, ValidationFailed) else exc.message, "error")
        return RedirectResponse(f"{_edit_url(past_id)}#send-back", status_code=303)
    db_session.commit()
    _tell("sent_back", past_id)
    flash(request, "Sent back with your note.", "success")
    return RedirectResponse("/admin/gallery", status_code=303)


def _preview(
    request: Request, db_session: Session, weave_client: WeaveClient, store: ObjectStore, past: PastProject, form
):
    content = past_projects.content(past)
    if form is not None:
        content, _ = _parse(_posted(form))
    # The gallery only ever links to checked links, so the preview doesn't show one it would refuse to save.
    bad_links = project_service.link_errors(repo_url=content.repo_url, demo_url=content.demo_url)
    team, unnamed = past_projects.credited(
        db_session, weave_client, content, minors=site_settings.current(db_session).gallery_minor_names
    )
    return templates.TemplateResponse(
        request,
        "gallery/preview.html",
        {
            "back_url": _edit_url(past.id),
            "published_when": "once you publish it" if past.published_at is None else "once you save it",
            "unsaved": form is not None,
            "title": content.title.strip(),
            "summary": content.summary.strip(),
            "tags": content.tags,
            "demo_url": None if "demo_url" in bad_links else (content.demo_url or "").strip() or None,
            "repo_url": None if "repo_url" in bad_links else (content.repo_url or "").strip() or None,
            "image_url": primary_image_url(store, past),
            "write_up": content.write_up,
            "spend_cents": None,
            "finished_on": content.finished_on,
            "team": team,
            "unnamed": unnamed,
        },
    )


@router.post("/past-projects/{past_id}/preview", dependencies=[Depends(verify_csrf_token)])
def preview_past_project(
    request: Request,
    past_id: uuid.UUID,
    db_session: Db,
    actor: Member,
    store: Store,
    weave_client: Weave,
    form: PostedForm,
):
    """The form's Preview button, which posts the unsaved fields to a new tab. Saves nothing."""
    past = past_projects.get(db_session, actor, past_id)
    return _preview(request, db_session, weave_client, store, past, form)


@router.get("/past-projects/{past_id}/preview")
def preview_saved_past_project(
    request: Request, past_id: uuid.UUID, db_session: Db, actor: Member, store: Store, weave_client: Weave
):
    """The entry as saved: for a browser that opens the button's new tab without its form, and for a link."""
    past = past_projects.get(db_session, actor, past_id)
    return _preview(request, db_session, weave_client, store, past, None)


@router.post("/past-projects/{past_id}/unpublish", dependencies=[Depends(verify_csrf_token)])
def unpublish_past_project(request: Request, past_id: uuid.UUID, db_session: Db, actor: Member):
    past_projects.unpublish(db_session, actor, past=past_projects.get(db_session, actor, past_id, lock=True))
    db_session.commit()
    flash(request, "Taken out of the gallery. It's a draft again.", "success")
    return RedirectResponse(_edit_url(past_id), status_code=303)


@router.post("/past-projects/{past_id}/delete", dependencies=[Depends(verify_csrf_token)])
def delete_past_project(request: Request, past_id: uuid.UUID, db_session: Db, actor: Member, store: Store):
    past = past_projects.get(db_session, actor, past_id, lock=True)
    title = past.title
    try:
        keys = past_projects.delete(db_session, actor, past=past)
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse(_edit_url(past_id), status_code=303)
    db_session.commit()
    past_projects.delete_files(store, keys)
    flash(request, f"Deleted {title}.", "success")
    return RedirectResponse("/admin/gallery" if actor.is_admin else "/past-projects", status_code=303)


# Images: called by the form's upload widgets (krater/web/static/js/screenshot-upload.js), as on a completion draft.


def _image_error(db_session: Session, exc: InvalidState | ValidationFailed) -> JSONResponse:
    db_session.rollback()
    if isinstance(exc, ValidationFailed):
        return JSONResponse({"errors": exc.errors}, status_code=422)
    return JSONResponse({"errors": {"screenshot": exc.message}}, status_code=409)


@router.post("/past-projects/{past_id}/images/presign", dependencies=[Depends(verify_csrf_token)])
def presign_past_image(
    past_id: uuid.UUID,
    db_session: Db,
    actor: Member,
    store: Store,
    content_type: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = screenshots.PRIMARY,
):
    past = past_projects.get(db_session, actor, past_id)
    try:
        upload = past_projects.presign_image(actor, past=past, content_type=content_type, role=role, store=store)
    except (InvalidState, ValidationFailed) as exc:
        return _image_error(db_session, exc)
    return JSONResponse({"key": upload.key, "url": upload.post.url, "fields": upload.post.fields})


@router.post("/past-projects/{past_id}/images/confirm", dependencies=[Depends(verify_csrf_token)])
def confirm_past_image(
    past_id: uuid.UUID,
    db_session: Db,
    actor: Member,
    store: Store,
    key: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = screenshots.PRIMARY,
):
    past = past_projects.get(db_session, actor, past_id, lock=True)
    try:
        replaced = past_projects.confirm_image(db_session, actor, past=past, key=key, role=role, store=store)
    except (InvalidState, ValidationFailed) as exc:
        return _image_error(db_session, exc)
    db_session.commit()
    past_projects.delete_files(store, replaced)
    return JSONResponse(_image_entry(store, past, key))


@router.post("/past-projects/{past_id}/images/{key:path}/delete", dependencies=[Depends(verify_csrf_token)])
def delete_past_image(request: Request, past_id: uuid.UUID, key: str, db_session: Db, actor: Member, store: Store):
    wants_json = request.headers.get("accept", "").startswith("application/json")
    past = past_projects.get(db_session, actor, past_id, lock=True)
    try:
        past_projects.remove_image(db_session, actor, past=past, key=key)
    except InvalidState as exc:
        if wants_json:
            return _image_error(db_session, exc)
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse(_edit_url(past_id), status_code=303)
    db_session.commit()
    past_projects.delete_files(store, [key])
    if wants_json:
        return JSONResponse({"removed": key})
    flash(request, "Image removed.", "success")
    return RedirectResponse(_edit_url(past_id), status_code=303)


__all__ = ["router"]
