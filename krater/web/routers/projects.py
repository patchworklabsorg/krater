"""Project pages: create, view, edit the draft, and every contextual action form on the detail page.

Routers are thin: every rule (who may do what, from what state) lives in `krater.services.projects`.
This module's job is parsing form input (including the dollars -> cents and email -> user-id
conversions), calling the service, and turning its domain errors into the right response -- see
`docs/SPEC.md` "Error handling" and CLAUDE.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from krater import providers
from krater.config import get_settings
from krater.db import get_session
from krater.models import (
    AuditEvent,
    HeldGrant,
    Project,
    ProjectRevision,
    ProjectStatus,
    Review,
    ReviewDecision,
    ReviewSource,
    RevisionKind,
    RevisionOutcome,
    User,
)
from krater.services import (
    application_edits,
    clearance,
    compute_jobs,
    compute_requests,
    definition_files,
    demographics,
    funding_holds,
    grants,
    ospool_grants,
    partner_usage,
    people,
    pricing,
    private_keys,
    project_updates,
    provider_settings,
    repo_access,
    residency,
    reviewer_notes,
    slack_membership,
    stash_archives,
    stash_follows,
    submit_checks,
    team_edits,
    teams,
)
from krater.services import budget as budget_service
from krater.services import projects as project_service
from krater.services import screenshots as screenshot_service
from krater.services import users as user_service
from krater.services.actor import Actor
from krater.services.budget import format_cents
from krater.services.budget_alerts import current_budget_flag
from krater.services.errors import (
    DemographicsCheckUnavailable,
    DemographicsRequired,
    DraftChanged,
    InvalidState,
    NotAllowed,
    NotAMember,
    NotFound,
    ValidationFailed,
)
from krater.services.launch_rules import LAUNCHABLE_STATUSES, hourly_cap_cents
from krater.slack import get_slack_client
from krater.stash.access import AccessChecker
from krater.storage import ObjectStore, StorageError, get_object_store
from krater.weave import WeaveClient, WeaveUnavailableError, get_weave_client
from krater.weave import links as weave_links
from krater.weave.links import demographics_form_url
from krater.web import application_form, estimator_form
from krater.web.csrf import verify_csrf_token
from krater.web.deps import current_user, fresh_actor
from krater.web.flash import flash
from krater.web.forms import PostedForm, parse_tags
from krater.web.money import InvalidDollarAmount, cents_to_input, parse_dollars
from krater.web.routers.gallery import primary_image_url, public_team
from krater.web.templates import templates
from krater.worker.app import (
    kick_quilt_delivery,
    kick_stash_archiving,
    slack_archive_channel,
    slack_invite_team,
    slack_notify_decision,
    slack_notify_revision_submitted,
    slack_post_admin_override,
    slack_post_application_edit,
    slack_remove_from_channel,
)

router = APIRouter()
logger = logging.getLogger(__name__)

Weave = Annotated[WeaveClient, Depends(get_weave_client)]


def get_stash_access(weave_client: Weave) -> Iterator[AccessChecker]:
    """The repository access check for one request (`krater.stash.access`). It asks Stash only when a submission
    carries a GitHub repository link. Tests override it."""
    checker = AccessChecker(get_settings(), weave_client)
    try:
        yield checker
    finally:
        checker.close()


StashAccess = Annotated[AccessChecker, Depends(get_stash_access)]

#: The session key that carries a repository refusal from "Save and submit for review" to the edit page it redirects
#: to, so the page marks the repository field without asking Stash again.
_REPO_REFUSAL_KEY = "repo_access_refusal"


def _access_url(project: Project, actor: Actor, *, completion: bool = False) -> str | None:
    """The repository link to ask Stash about, or `None`. Krater asks only when the submit could go through
    (`project_service.may_submit`), so a refused or repeated post spends none of Stash's 20 checks a minute."""
    if not project_service.may_submit(project, actor, completion=completion):
        return None
    return repo_access.url_to_check(project)


def _access_refusal(stash_access: AccessChecker, url: str | None) -> repo_access.Refusal | None:
    """Ask Stash about `url` (blocking, up to the access timeout). An `async` route runs this in the thread pool."""
    if url is None:
        return None
    return repo_access.refusal(url, stash_access.result(url))


def _url_key(url: str | None) -> str:
    """A short hash of a link: the session cookie holds this, not the link (a link can be 2048 characters)."""
    return hashlib.sha256((url or "").encode()).hexdigest()[:16]


def _remember_refusal(request: Request, project: Project, refusal: repo_access.Refusal) -> None:
    request.session[_REPO_REFUSAL_KEY] = {"project": str(project.id), "url": _url_key(refusal.url), **refusal.errors}


def _remembered_refusal(request: Request, project: Project) -> dict[str, str]:
    """The field error a "Save and submit for review" left for this project, once, while the link is unchanged.
    Every edit page takes it out of the session, so a refusal that was never shown cannot show later."""
    saved = request.session.pop(_REPO_REFUSAL_KEY, None)
    if (
        not isinstance(saved, dict)
        or saved.get("project") != str(project.id)
        or saved.get("url") != _url_key(project.repo_url)
    ):
        return {}
    message = saved.get("repo_url")
    return {"repo_url": message} if isinstance(message, str) else {}


#: Stash's answers for the submit checklist's repository item, by link: `(answer, when)`. A page view may ask Stash
#: at most once a minute per link (Stash allows 20 checks a minute in all), and a submit always asks afresh.
_CHECKLIST_ACCESS: dict[str, tuple[repo_access.AccessAnswer, float]] = {}
_CHECKLIST_ACCESS_SECONDS = 60.0
_CHECKLIST_ACCESS_MAX = 500


def _checklist_access(stash_access: AccessChecker, url: str) -> repo_access.AccessAnswer:
    now = time.monotonic()
    cached = _CHECKLIST_ACCESS.get(url)
    if cached is not None and now - cached[1] < _CHECKLIST_ACCESS_SECONDS:
        return cached[0]
    answer = stash_access.result(url)
    if len(_CHECKLIST_ACCESS) >= _CHECKLIST_ACCESS_MAX:
        _CHECKLIST_ACCESS.clear()
    _CHECKLIST_ACCESS[url] = (answer, now)
    return answer


def _remember_access(db_session: Session, project: Project, url: str, answer: repo_access.AccessAnswer) -> None:
    """Keep the answer on the draft for the admin list of drafts (`krater.services.drafts`), which never asks Stash."""
    draft = project_service.waiting_application(project)
    if draft is not None and repo_access.remember(draft, url, answer, now=datetime.now(UTC)):
        db_session.commit()


def _submit_checklist(
    db_session: Session, actor: Actor, project: Project, *, return_path: str
) -> submit_checks.Checklist | None:
    """The "Before you can submit" list for a proposal or amendment draft `actor` could submit now, else `None`. The
    repository item starts unasked: the page loads it (`submit_check_repository`)."""
    draft = project.current_revision
    if draft is None or draft.kind is RevisionKind.COMPLETION or not project_service.may_submit(project, actor):
        return None
    return submit_checks.checklist(
        db_session,
        get_slack_client(),
        actor,
        project,
        draft,
        return_to=f"{get_settings().base_url}{return_path}",
    )


#: `docs/SPEC.md` "Roles & authentication" -- shown when the Slack membership gate blocks a
#: submission. Plain text (flash messages aren't rendered as HTML), with the Weave URL spelled out so
#: it still reads as a link.
_SLACK_MEMBERSHIP_REQUIRED_MESSAGE = (
    "Join the Patchwork Labs Slack and accept the code of conduct before you can submit. "
    "Manage your account at {weave_url}, then try again. If your Slack account uses a different email "
    "from your Weave one, link it in Weave."
)
#: For a member Weave exempted from the code of conduct who is still a Slack guest: Weave promotes guests only when
#: they accept the code, so a Slack admin has to make them a full member.
_SLACK_PROMOTION_REQUIRED_MESSAGE = (
    "You're exempt from the code of conduct, but you're still a guest in the Patchwork Labs Slack, and Krater needs "
    "a full member to submit. Ask a Slack admin to make you a full member, then try again."
)


def _granted_note(revision: ProjectRevision) -> str:
    """The note for an approval of another amount: "Approved for $X of the $Y asked for.", or ", more than the"."""
    granted = format_cents(revision.budget_approved_cents)
    asked = format_cents(revision.budget_requested_cents)
    if revision.granted_more:
        return f"Approved for {granted}, more than the {asked} asked for."
    return f"Approved for {granted} of the {asked} asked for."


def _decision_message(db_session: Session, project: Project, revision: ProjectRevision, default: str) -> str:
    """The flash after a decision: says so when this approval's budget is held, for a funding hold or for the
    team's verification, and when somebody still has to choose where its jobs run."""
    message = _funding_message(db_session, project, revision, default)
    if revision.kind is RevisionKind.PROPOSAL and provider_settings.needs_source(db_session, project):
        message += " A reviewer or admin still has to choose where its jobs run."
    return message


def _funding_message(db_session: Session, project: Project, revision: ProjectRevision, default: str) -> str:
    if (
        revision.granted_other_amount
        and revision.outcome is RevisionOutcome.APPROVED
        and not grants.pending(db_session, project)
    ):
        return _granted_note(revision)
    held = grants.pending(db_session, project)
    if held is not None and held.revision_id == revision.id and project.funding_hold is not None:
        return (
            f"Approved as {funding_holds.LABELS[project.funding_hold].lower()}. Its budget of "
            f"{format_cents(held.amount_cents)} is held until an admin clears the hold."
        )
    if held is not None and held.revision_id == revision.id:
        return (
            f"Approved. Its budget of {format_cents(held.amount_cents)} is held until every team member is verified "
            "in Weave, and is added then."
        )
    return default


def _enforce_slack_membership(db_session: Session, actor: Actor) -> str | None:
    """`None` if `actor` passes the Slack membership gate (`docs/SPEC.md` "Roles & authentication"),
    else a user-facing error message to flash. Drafts are always allowed; this is only called from the
    submit routes, right before handing off to `project_service`. A Slack outage raises rather than
    guessing either way.

    Weave decides who needs Slack at all: a member of a sponsored project whose group waives the Patchwork Slack
    (`slack_required: false`) passes, and follows the review on the project page. A missing field means required."""
    if actor.slack_required is False:
        return None
    if slack_membership.is_full_slack_member(get_slack_client(), actor.user, weave_slack_member=actor.slack_member):
        return None
    if actor.code_of_conduct_required is False:
        return _SLACK_PROMOTION_REQUIRED_MESSAGE
    weave_url = get_settings().weave_issuer or "your Weave profile"
    return _SLACK_MEMBERSHIP_REQUIRED_MESSAGE.format(weave_url=weave_url)


# --------------------------------------------------------------------------------------------------
# Visibility: the team (and people invited to it), reviewers and admins only -- anyone else gets a 404, not a 403,
# so a project's existence doesn't leak to members who have no relationship to it.
# --------------------------------------------------------------------------------------------------


def _can_view(actor: Actor, project: Project) -> bool:
    return teams.has_conflict(project, actor.user.id) or actor.is_reviewer or actor.is_admin


def _get_visible_project(session: Session, actor: Actor, project_id: uuid.UUID) -> Project:
    project = project_service.get_project(session, project_id=project_id)
    if not _can_view(actor, project):
        raise NotFound(f"No project with id {project_id}.")
    return project


def _redirect_to_project(project_id: uuid.UUID) -> RedirectResponse:
    return RedirectResponse(f"/projects/{project_id}", status_code=303)


def _invalid_state_redirect(
    db_session: Session, request: Request, project_id: uuid.UUID, exc: InvalidState
) -> RedirectResponse:
    db_session.rollback()
    flash(request, exc.message, "error")
    return _redirect_to_project(project_id)


def _detail_with_errors(
    request: Request,
    db_session: Session,
    weave_client: WeaveClient,
    project: Project,
    actor: Actor,
    *,
    errors: dict[str, str],
    form: str,
    posted: dict[str, str | list[str]] | None = None,
):
    """The project page again, with `errors` and what was `posted` in the form they came from (`form`)."""
    db_session.rollback()
    context = _build_detail_context(
        db_session, weave_client, project, actor, errors=errors, error_form=form, posted=posted
    )
    return templates.TemplateResponse(request, "projects/detail.html", context, status_code=422)


def _success_redirect(
    db_session: Session,
    request: Request,
    project_id: uuid.UUID,
    message: str,
    *,
    after_commit: Callable[[], None] | None = None,
) -> RedirectResponse:
    """Commit, run `after_commit` (e.g. deferring a Slack job -- see `docs/SPEC.md` "deferred after the
    web request commits"), flash `message`, and redirect back to the project."""
    db_session.commit()
    if after_commit is not None:
        try:
            after_commit()
        except Exception:
            # The change is saved, and an error page would have the member do it again. The periodic Slack job posts a
            # review message, an update or a decision that was missed; a missed override is only on the page.
            logger.exception("krater: a job after a saved change to project %s wasn't queued", project_id)
    kick_quilt_delivery()
    kick_stash_archiving()
    flash(request, message, "success")
    return _redirect_to_project(project_id)


# --------------------------------------------------------------------------------------------------
# The application form: new proposals, and editing proposal/amendment drafts (krater.web.application_form)
# --------------------------------------------------------------------------------------------------


def _form_context(
    db_session: Session,
    actor: Actor,
    *,
    values: dict[str, str],
    errors: dict[str, str] | None = None,
    summaries: dict[str, str | None] | None = None,
    team: list[dict] | None = None,
    base_cents: int = 0,
) -> dict:
    return {
        "base_cents": base_cents,
        "values": values,
        "errors": errors or {},
        "summaries": summaries or {"poc": None, "full": None},
        "gpu_options": estimator_form.gpu_options(db_session),
        "applicant": {"name": actor.display_name, "email": actor.email, "sub": actor.user.weave_sub},
        "word_limits": project_service.WORD_LIMITS,
        "summary_max": project_service.SUMMARY_MAX_CHARS,
        "max_links": project_service.MAX_LINKS,
        "other_gpu": estimator_form.OTHER_GPU,
        "cpu_only": {"key": estimator_form.CPU_ONLY, "core_price": estimator_form.cpu_core_price_text(db_session)},
        "partner": estimator_form.partner_option(db_session),
        "team": team,
    }


def _fill_from_action(form_action: str) -> str | None:
    """The estimator whose "Estimate" button was pressed (the no-JavaScript path), if any."""
    prefix = form_action.removeprefix("estimate_")
    return prefix if form_action.startswith("estimate_") and prefix in application_form.SECTIONS else None


#: Flashed after "Save draft". Many drafts were left unsent by people who took saving for sending.
_DRAFT_SAVED = "Draft saved. It isn't sent to reviewers until you submit it."


def _wants_submit(form) -> tuple[bool, bool]:
    """`(submitting, criteria_read)` from the application form: "Save and submit for review" posts
    form_action=submit, with the Submission Criteria box in the same form."""
    return str(form.get("form_action", "save")) == "submit", str(form.get("criteria_read", "")) == "yes"


def _check_teammates(weave_client: WeaveClient, raw: str) -> str | None:
    """Why the "Invite teammates" entries can't all be invited, or `None` when every one is a Patchwork member."""
    entries = application_form.teammate_entries(raw)
    if any(people.is_email(entry) for entry in entries):
        return people.NO_EMAIL_SEARCH
    try:
        unknown = [entry for entry in entries if people.find_member(weave_client, entry) is None]
    except WeaveUnavailableError:
        return "Weave isn't answering, so Krater can't look your teammates up. Try again shortly."
    if unknown:
        return f"No Patchwork member has this Patchwork ID: {', '.join(unknown)}."
    return None


def _invite_teammates(db_session: Session, actor: Actor, weave_client: WeaveClient, project: Project, raw: str) -> None:
    for entry in application_form.teammate_entries(raw):
        try:
            teams.invite(db_session, actor, weave_client, project=project, query=entry)
        except ValidationFailed as exc:
            raise ValidationFailed({"teammates": f"{entry}: {exc.errors['member']}"}) from None


def _team_rows(weave_client: WeaveClient, session: Session, project: Project) -> list[dict]:
    users = list(session.scalars(sa.select(User).where(User.id.in_(teams.conflict_user_ids(project)))))
    names = people.names(weave_client, users)
    rows = [{"name": names[project.submitter_id], "lead": True}]
    rows += [{"name": names[m.user_id], "lead": False, "accepted": m.accepted} for m in project.members]
    return rows


@router.get("/projects/new")
def new_project_form(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    context = _form_context(db_session, actor, values=application_form.blank_values(get_settings()))
    return templates.TemplateResponse(request, "projects/new.html", context)


@router.post("/projects/new", dependencies=[Depends(verify_csrf_token)])
def create_project(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    stash_access: StashAccess,
    form: PostedForm,
):
    fill = _fill_from_action(str(form.get("form_action", "save")))
    submitting, criteria_read = _wants_submit(form)
    posted = application_form.parse(db_session, form, get_settings(), fill=fill)
    if submitting or fill is not None:
        posted.require_estimates()

    def _again(status_code: int):
        context = {"unsaved": True} | _form_context(
            db_session, actor, values=posted.values, errors=posted.errors, summaries=posted.summaries
        )
        return templates.TemplateResponse(request, "projects/new.html", context, status_code=status_code)

    if fill is not None:
        # The no-JS "Estimate" button: show the estimate and its amount without creating anything yet.
        return _again(422 if posted.errors else 200)
    if not posted.errors and (teammates_error := _check_teammates(weave_client, posted.values["teammates"])):
        posted.errors["teammates"] = teammates_error
    if posted.errors:
        return _again(422)

    changes = dict(posted.changes)
    project = project_service.create_project(
        db_session,
        actor,
        title=changes.pop("title"),
        repo_url=changes.pop("repo_url"),
        write_up=changes.pop("write_up"),
        budget_requested_cents=changes.pop("budget_requested_cents"),
        **changes,
    )
    try:
        _invite_teammates(db_session, actor, weave_client, project, posted.values["teammates"])
    except (ValidationFailed, WeaveUnavailableError) as exc:
        db_session.rollback()
        posted.errors["teammates"] = exc.errors["teammates"] if isinstance(exc, ValidationFailed) else str(exc)
        return _again(422)
    db_session.commit()
    if submitting:
        refusal = _access_refusal(stash_access, _access_url(project, actor))
        return _submit_application(
            request,
            db_session,
            actor,
            weave_client,
            store,
            refusal,
            project,
            criteria_read=criteria_read,
            saved=True,
        )
    _flash_draft_saved(request, posted)
    return RedirectResponse(f"/projects/{project.id}", status_code=303)


def _flash_draft_saved(request: Request, posted: application_form.Posted) -> None:
    flash(request, _DRAFT_SAVED, "success")
    unfinished = [
        name
        for prefix, name in (("poc", "proof of concept"), ("full", "finished product"))
        if any(key.startswith(f"{prefix}_") for key in posted.estimate_errors)
    ]
    if unfinished:
        flash(request, f"The {' and '.join(unfinished)} estimate isn't finished, so it wasn't kept.", "info")


def _require_editable_draft(project: Project) -> ProjectRevision | None:
    """The project's current draft, or `None` if there's nothing to edit right now."""
    draft = project.current_revision
    if draft is None or draft.submitted_at is not None or project.status in teams.CLOSED_STATUSES:
        return None
    return draft


def _image_entry(store: ObjectStore, project: Project, key: str) -> dict[str, str]:
    """An image for the edit page: its key (for Remove), a short-lived thumbnail URL, and the path the write-up's
    Markdown names it by."""
    return {"key": key, "url": store.presign_download(key), "path": screenshot_service.image_path(project.id, key)}


def _completion_values(project: Project, draft: ProjectRevision) -> dict:
    return {
        "title": project.title,
        "repo_url": project.repo_url or "",
        "write_up": draft.write_up,
        "demo_url": draft.demo_url or "",
        "links": "\n".join(draft.links),
        "tags": ", ".join(draft.tags),
    }


def _edit_context(
    db_session: Session,
    weave_client: WeaveClient,
    store: ObjectStore,
    actor: Actor,
    project: Project,
    draft: ProjectRevision,
    *,
    values: dict | None = None,
    errors: dict[str, str] | None = None,
    summaries: dict[str, str | None] | None = None,
    draft_version: str | None = None,
    changed_by_someone: bool = False,
) -> dict:
    """The edit page's context: the application form for a proposal or amendment, the completion form otherwise.
    `values` defaults to what the draft holds now. `draft_version` is the version `values` started from, when that
    isn't now's; `changed_by_someone` says that saving it was just refused for that."""
    versions = {
        "draft_version": draft_version or project_service.draft_version(project, draft),
        "changed_by_someone": changed_by_someone,
        "can_discard": project.status is ProjectStatus.APPROVED,
        "unsaved": values is not None,
        "sent_back": None,
    }
    if sent_back := _sent_back(project, project_service.admin_decisions(db_session, project)):
        said_by = sa.select(User).where(User.id.in_({who for who, _ in sent_back["reasons"]} - {None}))
        versions["sent_back"] = sent_back
        versions["names_by_id"] = people.names(weave_client, list(db_session.scalars(said_by)))
    if draft.kind is RevisionKind.COMPLETION:
        return versions | {
            "project": project,
            "draft": draft,
            "values": values or _completion_values(project, draft),
            "errors": errors or {},
            "primary_image": next((_image_entry(store, project, key) for key in draft.screenshot_keys), None),
            "inline_images": [_image_entry(store, project, key) for key in draft.image_keys],
            "max_inline_images": screenshot_service.MAX_INLINE_IMAGES,
            "max_screenshot_bytes": screenshot_service.MAX_SCREENSHOT_BYTES,
            "max_links": project_service.MAX_LINKS,
        }
    return versions | {
        "project": project,
        "draft": draft,
        "submit_checklist": _submit_checklist(db_session, actor, project, return_path=f"/projects/{project.id}/edit"),
        **_form_context(
            db_session,
            actor,
            values=values or application_form.values_from_draft(project, draft, get_settings()),
            errors=errors,
            summaries=summaries or application_form.summaries_from_draft(draft),
            team=_team_rows(weave_client, db_session, project),
            base_cents=_amendment_base(db_session, project, draft),
        ),
    }


def _amendment_base(session: Session, project: Project, draft: ProjectRevision) -> int:
    """What an amendment's estimate adds to: the budget approved so far, counting a held grant. Zero for a proposal."""
    return grants.committed_cents(session, project) if draft.kind is RevisionKind.AMENDMENT else 0


def _editable(request: Request, db_session: Session, actor: Actor, project_id: uuid.UUID):
    """`(project, draft)` when `actor` may edit the project's draft now; else `(project, None)` after a flash."""
    project = _get_visible_project(db_session, actor, project_id)
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may edit it.")
    draft = _require_editable_draft(project)
    if draft is None:
        flash(request, "This project has no draft to edit right now.", "error")
    return project, draft


@router.get("/projects/{project_id}/edit")
def edit_draft_form(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
):
    project, draft = _editable(request, db_session, actor, project_id)
    if draft is None:
        return _redirect_to_project(project.id)
    errors = None
    refusal_errors = _remembered_refusal(request, project)
    if request.query_params.get("check") and draft.kind is not RevisionKind.COMPLETION:
        # After "Save and submit for review" was refused: mark what stops the draft from being submitted. The box is
        # unticked again either way, so it's marked only when it was the one thing missing. A repository Stash
        # couldn't read comes from the session: the page doesn't ask Stash again.
        errors = project_service.application_errors(project, draft)
        if set(errors) != {"criteria_read"}:
            errors.pop("criteria_read", None)
        errors |= refusal_errors
    context = _edit_context(db_session, weave_client, store, actor, project, draft, errors=errors)
    return templates.TemplateResponse(request, "projects/edit.html", context)


@router.post("/projects/{project_id}/edit", dependencies=[Depends(verify_csrf_token)])
def update_draft(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    stash_access: StashAccess,
    form: PostedForm,
):
    project, draft = _editable(request, db_session, actor, project_id)
    if draft is None:
        return _redirect_to_project(project.id)
    version = str(form.get("draft_version", "")) or None  # none on a form loaded before the field existed

    if draft.kind is RevisionKind.COMPLETION:
        values = {key: str(form.get(key, "")) for key in _COMPLETION_FIELDS}
        if "links" not in form:  # a form loaded before the field existed: show and keep the draft's links
            values["links"] = "\n".join(draft.links)
        errors = project_service.link_errors(repo_url=values["repo_url"], demo_url=values["demo_url"])
        errors |= application_form.links_errors(values["links"])
        errors |= private_keys.errors(values, refused=errors)
        if errors:
            context = _edit_context(
                db_session,
                weave_client,
                store,
                actor,
                project,
                draft,
                values=values,
                errors=errors,
                draft_version=version,
            )
            return templates.TemplateResponse(request, "projects/edit.html", context, status_code=422)
        try:
            project_service.update_draft(
                db_session,
                actor,
                project=project,
                title=values["title"],
                repo_url=values["repo_url"],  # "" clears it
                write_up=values["write_up"],
                demo_url=values["demo_url"],  # "" clears it
                # A form loaded before the field existed leaves the draft's links as they are.
                links=application_form.link_lines(values["links"]) if "links" in form else None,
                tags=parse_tags(values["tags"]),
                expected_version=version,
            )
        except DraftChanged:
            db_session.rollback()
            context = _edit_context(
                db_session, weave_client, store, actor, project, draft, values=values, changed_by_someone=True
            )
            return templates.TemplateResponse(request, "projects/edit.html", context, status_code=409)
        db_session.commit()
        if _wants_submit(form)[0]:
            return _submit_completion(
                request, db_session, actor, weave_client, store, stash_access, project, saved=True
            )
        flash(request, _DRAFT_SAVED, "success")
        return RedirectResponse(f"/projects/{project.id}/edit", status_code=303)

    fill = _fill_from_action(str(form.get("form_action", "save")))
    submitting, criteria_read = _wants_submit(form)
    posted = application_form.parse(
        db_session, form, get_settings(), fill=fill, base_cents=_amendment_base(db_session, project, draft), draft=draft
    )
    if submitting or fill is not None:
        posted.require_estimates()
    if "links" not in form:  # a form loaded before the field existed: show the draft's links if it comes back
        posted.values["links"] = "\n".join(draft.links)

    def _again(status_code: int, *, changed_by_someone: bool = False):
        context = _edit_context(
            db_session,
            weave_client,
            store,
            actor,
            project,
            draft,
            values=posted.values,
            errors=posted.errors,
            summaries=posted.summaries,
            # After a refusal, the version now: saving again is the member's choice to replace the other change.
            draft_version=None if changed_by_someone else version,
            changed_by_someone=changed_by_someone,
        )
        return templates.TemplateResponse(request, "projects/edit.html", context, status_code=status_code)

    if fill is not None:
        return _again(422 if posted.errors else 200)
    if not posted.errors and (teammates_error := _check_teammates(weave_client, posted.values["teammates"])):
        posted.errors["teammates"] = teammates_error
    if posted.errors:
        return _again(422)

    try:
        project_service.update_draft(db_session, actor, project=project, **posted.changes, expected_version=version)
    except DraftChanged:
        db_session.rollback()
        return _again(409, changed_by_someone=True)
    try:
        _invite_teammates(db_session, actor, weave_client, project, posted.values["teammates"])
    except (ValidationFailed, WeaveUnavailableError) as exc:
        db_session.rollback()
        db_session.refresh(project)
        posted.errors["teammates"] = exc.errors["teammates"] if isinstance(exc, ValidationFailed) else str(exc)
        return _again(422)
    db_session.commit()
    if submitting:
        refusal = _access_refusal(stash_access, _access_url(project, actor))
        return _submit_application(
            request,
            db_session,
            actor,
            weave_client,
            store,
            refusal,
            project,
            criteria_read=criteria_read,
            saved=True,
        )
    _flash_draft_saved(request, posted)
    return RedirectResponse(f"/projects/{project.id}/edit", status_code=303)


# --------------------------------------------------------------------------------------------------
# The team editing its application in review (krater.services.team_edits)
# --------------------------------------------------------------------------------------------------


def _in_review(request: Request, db_session: Session, actor: Actor, project_id: uuid.UUID):
    """`(project, revision)` when `actor`'s team may edit its proposal in review now; else `(project, None)` after a
    flash."""
    project = _get_visible_project(db_session, actor, project_id)
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may edit its application.")
    revision = team_edits.pending_revision(project)
    if revision is None:
        flash(request, "Only a proposal waiting for review can be edited this way.", "error")
    return project, revision


def _in_review_page(
    request: Request,
    db_session: Session,
    weave_client: WeaveClient,
    store: ObjectStore,
    actor: Actor,
    project: Project,
    revision: ProjectRevision,
    *,
    status_code: int = 200,
    note: str = "",
    **kwargs,
):
    context = _edit_context(db_session, weave_client, store, actor, project, revision, **kwargs)
    context |= {
        "in_review": True,
        "form_url": f"/projects/{project.id}/edit-in-review",
        "note": note,
        "not_saved": status_code == 422,
    }
    return templates.TemplateResponse(request, "projects/edit.html", context, status_code=status_code)


@router.get("/projects/{project_id}/edit-in-review")
def edit_in_review_form(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
):
    project, revision = _in_review(request, db_session, actor, project_id)
    if revision is None:
        return _redirect_to_project(project.id)
    return _in_review_page(request, db_session, weave_client, store, actor, project, revision)


@router.post("/projects/{project_id}/edit-in-review", dependencies=[Depends(verify_csrf_token)])
def edit_in_review(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    stash_access: StashAccess,
    form: PostedForm,
):
    project, revision = _in_review(request, db_session, actor, project_id)
    if revision is None:
        return _redirect_to_project(project.id)
    note = str(form.get("note", ""))
    fill = _fill_from_action(str(form.get("form_action", "save")))
    posted = application_form.parse(db_session, form, get_settings(), fill=fill, draft=revision)
    posted.require_estimates()
    if "links" not in form:
        posted.values["links"] = "\n".join(revision.links)

    def _again(status_code: int, errors: dict[str, str] | None = None):
        return _in_review_page(
            request,
            db_session,
            weave_client,
            store,
            actor,
            project,
            revision,
            status_code=status_code,
            note=note,
            values=posted.values,
            errors=errors if errors is not None else posted.errors,
            summaries=posted.summaries,
        )

    if fill is not None:
        return _again(422 if posted.errors else 200)
    if not posted.errors and (teammates_error := _check_teammates(weave_client, posted.values["teammates"])):
        posted.errors["teammates"] = teammates_error
    if posted.errors:
        return _again(422)

    # A new GitHub repository link must be one Stash can read, as at submit. Asked before the lock.
    new_repo = (posted.changes.get("repo_url") or "").strip()
    if new_repo and new_repo != (project.repo_url or "") and repo_access.is_github(new_repo):
        refusal = _access_refusal(stash_access, new_repo)
        if refusal is not None:
            return _again(422, posted.errors | refusal.errors)

    try:
        edited = team_edits.edit(db_session, actor, project, changes=posted.changes, note=note)
        _invite_teammates(db_session, actor, weave_client, project, posted.values["teammates"])
    except ValidationFailed as exc:
        db_session.rollback()
        db_session.refresh(project)
        return _again(422, posted.errors | exc.errors)
    except WeaveUnavailableError as exc:
        db_session.rollback()
        db_session.refresh(project)
        return _again(422, posted.errors | {"teammates": str(exc)})
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    if not edited.fields:
        db_session.commit()  # invitations, if any
        flash(request, "Nothing changed in the application.", "info")
        return _redirect_to_project(project.id)

    change = team_edits.describe(edited)
    clean_note = note.strip()

    def _notify() -> None:
        slack_post_application_edit.defer(
            project_id=str(project.id), actor_sub=actor.user.weave_sub, change=change, reason=clean_note
        )

    return _success_redirect(
        db_session,
        request,
        project.id,
        "Application saved. Reviewers see the change in the project's channel, and their reviews stand.",
        after_commit=_notify,
    )


# --------------------------------------------------------------------------------------------------
# Detail page: read model + which action forms this viewer may use
# --------------------------------------------------------------------------------------------------


#: How long a project's page says that an amendment wasn't approved. The project goes on as it was, so nothing the team
#: does ends the notice, as submitting again ends the others.
_AMENDMENT_NOTICE = timedelta(days=14)


def _sent_back(project: Project, admin_decisions: dict[uuid.UUID, list[AuditEvent]]) -> dict | None:
    """What the team must read before it does anything else: the newest decision was a rejection. Its revision and its
    reasons, with who gave each, or `None` when nothing was sent back, or the team went on to something else."""
    if project.status in teams.CLOSED_STATUSES:
        return None
    newest_first = sorted(project.revisions, key=lambda revision: revision.number, reverse=True)
    decided = next((revision for revision in newest_first if revision.submitted_at is not None), None)
    if decided is None or decided.outcome is not RevisionOutcome.REJECTED:
        return None
    draft = newest_first[0]
    if draft.kind is not decided.kind:
        return None
    said = [r for r in decided.reviews if r.decision is ReviewDecision.REJECT]
    said += [e for e in admin_decisions.get(decided.id, []) if e.action == "admin_reject"]
    if not said:
        return None
    if draft is decided and datetime.now(UTC) - max(one.created_at for one in said) > _AMENDMENT_NOTICE:
        return None
    reasons = [(one.reviewer_id if isinstance(one, Review) else one.actor_id, one.reason) for one in said if one.reason]
    return {"revision": decided, "reasons": reasons}


def _build_detail_context(
    session: Session,
    weave_client: WeaveClient,
    project: Project,
    actor: Actor,
    *,
    errors: dict[str, str] | None = None,
    error_form: str | None = None,
    posted: dict[str, str] | None = None,
    demographics_error: str | None = None,
) -> dict:
    summary = project_service.project_summary(session, project=project)
    revisions = sorted(project.revisions, key=lambda revision: revision.number, reverse=True)

    reviewer_ids = {review.reviewer_id for revision in revisions for review in revision.reviews}
    updates = project_updates.list_for(session, actor, project)
    author_ids = {view.update.author_id for view in updates}
    # Reviewers' edits of a submitted application, listed under the revision they changed.
    application_edits_by_revision = application_edits.edits_by_revision(session, project)
    editor_ids = {record.actor_id for records in application_edits_by_revision.values() for record in records}
    admin_decisions = project_service.admin_decisions(session, project)
    editor_ids |= {event.actor_id for events in admin_decisions.values() for event in events}
    user_ids = (
        reviewer_ids | author_ids | editor_ids | {project.submitter_id} | {member.user_id for member in project.members}
    ) - {None}
    users = list(session.scalars(sa.select(User).where(User.id.in_(user_ids))))
    names_by_id = people.names(weave_client, users)
    subs_by_id = {user.id: user.weave_sub for user in users}

    is_lead = actor.user.id == project.submitter_id
    is_team = teams.on_team(project, actor.user.id)
    conflicted = teams.has_conflict(project, actor.user.id)
    team_open = project.status not in teams.CLOSED_STATUSES
    team = [{"name": names_by_id[project.submitter_id], "sub": subs_by_id[project.submitter_id], "lead": True}]
    for member in project.members:
        team.append(
            {
                "id": member.id,
                "name": names_by_id[member.user_id],
                "sub": subs_by_id[member.user_id],
                "accepted": member.accepted,
                "is_me": member.user_id == actor.user.id,
                "can_remove": team_open and (is_lead or actor.is_admin or member.user_id == actor.user.id),
            }
        )
    my_invitation = next((m for m in project.members if m.user_id == actor.user.id and not m.accepted), None)
    current = project.current_revision
    # A draft left open when the project was withdrawn is history, not work to carry on.
    has_draft = current is not None and current.submitted_at is None and project.status not in teams.CLOSED_STATUSES
    current_is_pending = (
        current is not None and current.submitted_at is not None and current.outcome is RevisionOutcome.PENDING
    )
    can_review = actor.is_reviewer and not conflicted and current_is_pending
    needs_source = provider_settings.needs_source(session, project)
    compute_offered = (
        provider_settings.offered_at_approval(session, project)
        if needs_source or (current_is_pending and current.kind is RevisionKind.PROPOSAL)
        else []
    )

    compute_on = get_settings().compute_on
    budget_flag = None
    if compute_on:
        budget_flag = current_budget_flag(
            session,
            project,
            ceiling_cents=budget_service.ceiling_cents(session, project),
            spend_cents=budget_service.latest_spend_cents(session, project),
            warn_percents=get_settings().budget_warn_percents,
        )

    image_url = primary_image_url(get_object_store(), current)

    # The project's budget and compute are held until Weave clears every team member: their ID verification passed
    # (for a member under 18, with a parent or guardian on the call; docs/SPEC.md "Verification before funding"). A
    # finished project runs nothing, so it doesn't ask. `None` means Weave couldn't say right now; releasing a grant
    # and starting compute check Weave fresh. `held_grant` is the budget an approval granted that is waiting for that.
    # The page lists the whole team while anyone is waiting, so who is already verified shows too.
    verification_team = (
        clearance.team_for_display(session, weave_client, project)
        if project.status not in teams.CLOSED_STATUSES
        else []
    )
    verification_pending = (
        None if verification_team is None else [member for member in verification_team if not member.cleared]
    )
    held_grant = grants.pending(session, project)

    # Only verified US residents may use OSPool capacity (`krater.services.residency`). Reviewers and admins see
    # it, to pick the projects to send to OSPool. `None` means Weave couldn't say right now.
    team_residency = (
        residency.team_status_for_display(session, weave_client, project)
        if actor.is_reviewer or actor.is_admin
        else None
    )

    # An OSPool grant funds the project outside Krater, and its usage comes from OSG's accounting
    # (`krater.services.ospool_grants`). Admins record one, and set what its usage is valued at.
    ospool_grant = ospool_grants.for_project(session, project)
    can_record_ospool = (
        actor.is_admin and not conflicted and ospool_grant is None and project.status in funding_holds.HOLDABLE_STATUSES
    )
    can_value_ospool = actor.is_admin and not conflicted and ospool_grant is not None
    # Who reads the OSPool's name here (docs/SPEC.md "OSPool grants"): on a granted project its team, reviewers and
    # admins; the residency line names it to admins on any project.
    ospool_named = ospool_grant is not None and ospool_grants.names_ospool(actor, project)
    estimated = project.approved_revision or current
    # An admin may change the team's answers and compute, for a partner (`krater.services.application_edits`,
    # `krater.services.compute_requests`). The team, reviewers and admins see every change in the change log.
    edited_revision = compute_requests.revision_for(project)
    can_adjust_compute = compute_requests.can_adjust(actor, project)
    change_log = compute_requests.change_log(session, project) if is_team or actor.is_reviewer or actor.is_admin else []
    change_log_names = {sub: people.lookup(weave_client, sub).label for sub in compute_requests.actor_subs(change_log)}
    ospool_estimate = (estimated.poc_ask if estimated is not None else None) or {}

    # For each revision with an estimate, whether the amount it asks for has drifted far enough from that estimate to
    # flag for reviewers -- e.g. the team estimated one thing, then typed a requested amount well past it. An
    # amendment's estimate is the extra compute, so it's compared with what the amendment adds to the ceiling; that's
    # only known while it's undecided, so a decided amendment isn't flagged.
    threshold_percent = get_settings().budget_estimate_flag_threshold_percent
    estimate_mismatch_by_revision: dict[uuid.UUID, bool] = {}
    amendment_adds_cents = None
    if current is not None and current.kind is RevisionKind.AMENDMENT and current.outcome is RevisionOutcome.PENDING:
        amendment_adds_cents = current.budget_requested_cents - grants.committed_cents(session, project)
    for revision in revisions:
        estimate = revision.budget_estimate
        if not estimate or revision.kind is RevisionKind.COMPLETION:
            continue
        asked_cents = revision.budget_requested_cents
        if revision.kind is RevisionKind.AMENDMENT:
            # A top-up request's estimate is the approved application's, not sized to the top-up: don't flag it.
            if revision is not current or amendment_adds_cents is None or revision.topup is not None:
                continue
            asked_cents = amendment_adds_cents
        total_cents = estimate.get("total_cents", 0)
        if total_cents > 0:
            diff_percent = abs(asked_cents - total_cents) / total_cents * 100
            estimate_mismatch_by_revision[revision.id] = diff_percent > threshold_percent

    # Reviewers and admins see Stash's copy of each submitted link (`krater.services.stash_archives`). The team
    # sees only the links Stash could not archive because of the link itself: private, or leading nowhere.
    # Below them, the last copy made after each stopped follow, then each follow of the repository once, with its
    # count of copies and timeline (`krater.services.stash_follows`).
    archives: list[stash_archives.ArchiveDisplay] = []
    follows: list[stash_follows.FollowDisplay] = []
    stash_problems: list[stash_archives.ArchiveDisplay] = []
    output_problems: list[stash_archives.ArchiveDisplay] = []
    if actor.is_reviewer or actor.is_admin:
        rows = [
            *stash_archives.for_project(session, project),
            *stash_archives.outputs_for_project(session, project),
            *stash_archives.last_for_project(session, project),
        ]
        archives = [stash_archives.display(row) for row in rows]
        follows = stash_follows.lines(session, project)
    if is_team:
        stash_problems = stash_archives.problems_for_team(session, project)
        if project_updates.can_post(actor, project):  # the way to fix one is a new update
            output_problems = stash_archives.output_problems_for_team(session, project)

    return {
        "project": project,
        "summary": summary,
        "partner_usage": partner_usage.for_project(session, project),
        "stash_archives": archives,
        "stash_follows": follows,
        "stash_problems": stash_problems,
        "output_problems": output_problems,
        "budget_flag": budget_flag,
        "primary_image_url": image_url,
        "verification_pending": verification_pending,
        "verification_team": verification_team,
        "held_grant": held_grant,
        "weave_verification_url": weave_links.verification_url(),
        "team_residency": team_residency,
        "show_residency": actor.is_reviewer or actor.is_admin,
        "revisions": revisions,
        "admin_decisions": admin_decisions,
        "sent_back": _sent_back(project, admin_decisions) if is_team else None,
        "estimate_mismatch_by_revision": estimate_mismatch_by_revision,
        "amendment_adds_cents": amendment_adds_cents,
        "names_by_id": names_by_id,
        # Progress updates and top-up requests (`krater.services.project_updates`), newest first.
        "updates": updates,
        "can_post_update": project_updates.can_post(actor, project),
        "can_request_topup": project_updates.can_post(actor, project) and project_updates.can_request_topup(project),
        "is_team": is_team,
        "team": team,
        "my_invitation": my_invitation,
        "can_invite": team_open and not project.admin_test and (is_team or actor.is_admin),
        "is_admin": actor.is_admin,
        "show_compute_off_notice": not compute_on and project.status in LAUNCHABLE_STATUSES,
        # Before a first approval there's no budget to run on, so the page doesn't point at Compute.
        "compute_on": compute_on and (project.approved_revision_id is not None or project.admin_test),
        # A definition file may go to the reviewers with the proposal, so this doesn't wait for the approval.
        "definitions_on": compute_on and definition_files.enabled(),
        "can_edit_draft": is_team and has_draft,
        "can_submit": is_team and has_draft and current.kind is not RevisionKind.COMPLETION,
        "submit_checklist": _submit_checklist(session, actor, project, return_path=f"/projects/{project.id}")
        if is_team and has_draft and current.kind is not RevisionKind.COMPLETION
        else None,
        "can_submit_completion": is_team and has_draft and current.kind is RevisionKind.COMPLETION,
        "can_edit_in_review": team_edits.can_edit(actor, project),
        "can_start_amendment": is_team
        and not project.admin_test
        and project.status is ProjectStatus.APPROVED
        and not has_draft
        and not project_service.amendment_in_review(project),
        "can_start_completion": is_team
        and not project.admin_test
        and project.status is ProjectStatus.APPROVED
        and not has_draft
        and not project_service.amendment_in_review(project),
        "can_withdraw": is_lead and not project.admin_test and project.status not in teams.CLOSED_STATUSES,
        "can_review": can_review,
        # A proposal or amendment approval may be held for funding (`krater.services.funding_holds`).
        # A partner-funded project takes no Krater budget, so there's nothing to hold.
        "can_hold_funding": current_is_pending and current.kind is not RevisionKind.COMPLETION and ospool_grant is None,
        "funding_hold_choices": [(hold.value, label) for hold, label in funding_holds.LABELS.items()],
        # Whoever approves a proposal chooses where its jobs run (`provider_settings.choose_at_approval`). After an
        # approval that didn't, such as Slack's, a reviewer or admin chooses on this page (`choose_later`).
        "compute_offered": [providers.info(name) for name in compute_offered],
        "compute_chosen": provider_settings.allowed_for(session, project) or [],
        "needs_source": needs_source,
        "can_choose_compute": needs_source and not conflicted and (actor.is_reviewer or actor.is_admin),
        # An approver may grant less or more than a proposal asks for, or approve another new total for an amendment
        # that adds budget (`project_service.record_review`). The field starts at the full request.
        "can_grant_less": current_is_pending
        and (
            current.kind is RevisionKind.PROPOSAL
            or (current.kind is RevisionKind.AMENDMENT and (amendment_adds_cents or 0) > 0)
        ),
        "grant_input": cents_to_input(current.budget_requested_cents) if current is not None else "",
        # "OSPool" when an OSPool grant funds it, else its funding hold, else "Awaiting verification" while its budget
        # is held or Weave hasn't cleared the team.
        "approval_hold": funding_holds.approval_label(
            project,
            verification_held=held_grant is not None or bool(verification_pending),
            ospool=ospool_grant is not None,
            ospool_named=ospool_named,
        ),
        "funding_hold_explanation": funding_holds.EXPLANATIONS[project.funding_hold]
        if project.funding_hold is not None and project.status not in teams.CLOSED_STATUSES
        else None,
        "can_admin_set_funding_hold": actor.is_admin and project.status in funding_holds.HOLDABLE_STATUSES,
        # Admin overrides on your own project: deciding it is off entirely, and adding budget is refused by the
        # service (cutting it is still allowed), so the page explains why instead of offering the form.
        "admin_own_project": actor.is_admin and conflicted,
        "can_admin_decide": actor.is_admin and current_is_pending and not conflicted,
        "can_admin_adjust_budget": actor.is_admin
        and project.status in (ProjectStatus.APPROVED, ProjectStatus.PENDING_COMPLETION_REVIEW),
        "can_admin_reclaim": actor.is_admin and summary.ceiling_cents > 0,
        "can_admin_withdraw": actor.is_admin and not project.admin_test and project.status not in teams.CLOSED_STATUSES,
        "hourly_cap_cents": hourly_cap_cents(project, get_settings()),
        "live_jobs": compute_jobs.count_live(session, project.id),
        "hourly_cap_is_default": project.max_hourly_cost_cents is None,
        "hourly_cap_input": ""
        if project.max_hourly_cost_cents is None
        else cents_to_input(project.max_hourly_cost_cents),
        "default_hourly_cap_cents": get_settings().compute_max_hourly_cost_cents,
        "can_admin_set_hourly_cap": actor.is_admin and project.status not in teams.CLOSED_STATUSES,
        "edited_revision": edited_revision,
        "can_admin_adjust_compute": can_adjust_compute,
        "compute_inputs": _compute_inputs(edited_revision) if can_adjust_compute else {},
        "compute_gpu_choices": pricing.list_accelerator_names(session) if can_adjust_compute else [],
        "cpu_only_name": pricing.CPU_ONLY_NAME,
        "change_log": change_log,
        "change_log_names": change_log_names,
        "can_edit_notes": reviewer_notes.can_use(actor, project),
        "can_edit_application": application_edits.can_edit(actor, project)
        and application_edits.target_revision(session, project) is not None,
        "application_edits": application_edits_by_revision,
        "notes_max_chars": reviewer_notes.MAX_CHARS,
        "ospool_grant": ospool_grant,
        "ospool_named": ospool_named,
        "residency_names_ospool": ospool_named or actor.is_admin,
        "ospool_summary": ospool_grants.summary(ospool_grant) if ospool_grant is not None else None,
        "ospool_rate_text": ospool_grants.rate_text(ospool_grant) if ospool_grant is not None else "",
        "ospool_cpu_rate_text": ospool_grants.cpu_rate_text(session) if ospool_grant is not None else "",
        "ospool_rate_input": f"{Decimal(ospool_grant.rate_override_microusd) / 1_000_000:f}".rstrip("0").rstrip(".")
        if ospool_grant is not None and ospool_grant.rate_override_microusd is not None
        else "",
        "can_admin_record_ospool": can_record_ospool,
        "can_admin_value_ospool": can_value_ospool,
        "ospool_gpu_choices": pricing.list_accelerator_names(session) if can_record_ospool or can_value_ospool else [],
        # The GPU the team estimated with (or an admin changed it to), to value the usage as unless the admin picks
        # another.
        "ospool_gpu_default": ospool_estimate.get("accelerator_name", ""),
        "ospool_today": datetime.now(UTC).date().isoformat(),
        "errors": errors or {},
        "error_form": error_form,
        "posted": posted or {},
        # Set only when the demographics gate refused a submission (`submit_project`).
        "demographics_error": demographics_error,
        "demographics_url": demographics_form_url(f"{get_settings().base_url}/projects/{project.id}")
        if demographics_error
        else None,
    }


@router.get("/projects/{project_id}")
def project_detail(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
):
    project = _get_visible_project(db_session, actor, project_id)
    # "Save and submit for review" redirects here when the demographics gate refuses (`_submit_application`).
    demographics_error = None
    if request.query_params.get("demographics") == "required" and teams.on_team(project, actor.user.id):
        demographics_error = str(DemographicsRequired())
    context = _build_detail_context(db_session, weave_client, project, actor, demographics_error=demographics_error)
    return templates.TemplateResponse(request, "projects/detail.html", context)


@router.get("/projects/{project_id}/submit-checks/repository")
def submit_check_repository(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    stash_access: StashAccess,
):
    """The checklist's repository item, which the page loads after it shows (Stash can take seconds). Only the team,
    and only while a submit could go through; Stash's answer is kept a minute per link (`_checklist_access`)."""
    project = _get_visible_project(db_session, actor, project_id)
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may see this.")
    url = _access_url(project, actor)
    db_session.rollback()  # end the read before a slow call
    answer = _checklist_access(stash_access, url) if url is not None else None
    if answer is not None:
        _remember_access(db_session, project, url, answer)
    item = submit_checks.repository_item(project, answer) if answer is not None else None
    return templates.TemplateResponse(request, "projects/_submit_check_item.html", {"item": item})


# --------------------------------------------------------------------------------------------------
# Submitter actions
# --------------------------------------------------------------------------------------------------


#: Flashed before the reason when "Save and submit for review" saved the draft but couldn't submit it.
_SAVED_NOT_SUBMITTED = "Your draft is saved, but it isn't submitted yet."


def _submit_application(
    request: Request,
    db_session: Session,
    actor: Actor,
    weave_client: WeaveClient,
    store: ObjectStore,
    refusal: repo_access.Refusal | None,
    project: Project,
    *,
    criteria_read: bool,
    saved: bool = False,
):
    """Submit the project's proposal or amendment draft for review, with every check the submit button has: Slack
    membership, the application's answers and the criteria box (`project_service.submit`), a GitHub repository Stash
    can read (`refusal`, which the caller got from Stash before the lock), then Weave's demographics. `saved` says
    "Save and submit for review" has just saved and committed the draft, so a refusal says it's kept."""
    membership_error = _enforce_slack_membership(db_session, actor)
    if membership_error is not None:
        db_session.rollback()
        if saved:
            flash(request, _SAVED_NOT_SUBMITTED, "success")
        flash(request, membership_error, "error")
        return _redirect_to_project(project.id)

    # Ask Weave about the demographics answers now, before `submit` locks the project row, so a slow Weave never holds
    # the lock. The answer is used after the other checks (below), so a member fixes missing answers first.
    demographics_error: DemographicsRequired | DemographicsCheckUnavailable | None = None
    try:
        demographics.require_answered(weave_client, actor.user)
    except (DemographicsRequired, DemographicsCheckUnavailable) as exc:
        demographics_error = exc

    answer_errors: dict[str, str] = {}
    try:
        project_service.submit(db_session, actor, project=project, criteria_read=criteria_read)
    except ValidationFailed as exc:
        answer_errors = exc.errors
    except InvalidState as exc:
        if saved:
            flash(request, _SAVED_NOT_SUBMITTED, "success")
        return _invalid_state_redirect(db_session, request, project.id, exc)
    if answer_errors or refusal is not None:
        db_session.rollback()
        if saved:
            flash(request, _SAVED_NOT_SUBMITTED, "success")
        if refusal is not None:
            flash(request, refusal.message, "error")
        if set(answer_errors) == {"criteria_read"}:
            # Every answer is there: only the Submission Criteria box was left unticked.
            flash(request, answer_errors["criteria_read"], "error")
        elif answer_errors:
            flash(request, "Some answers are missing or too long. They're marked below.", "error")
        if saved:
            # The edits are committed, so redirect (a reload can't post the form again, which for a new proposal
            # would make a second one); the edit page marks the same answers (`check`), and the repository field
            # from the session.
            if refusal is not None:
                _remember_refusal(request, project, refusal)
            return RedirectResponse(f"/projects/{project.id}/edit?check=1", status_code=303)
        errors = answer_errors | (refusal.errors if refusal is not None else {})
        context = _edit_context(
            db_session, weave_client, store, actor, project, project.current_revision, errors=errors
        )
        return templates.TemplateResponse(request, "projects/edit.html", context, status_code=422)

    # The demographics gate runs last, so a member fixes missing answers first. The rollback undoes the submit and
    # leaves the saved draft as it was. The page links to Weave's form, which sends the member back here.
    if isinstance(demographics_error, DemographicsRequired):
        db_session.rollback()  # DemographicsRequired's message says the draft is saved
        if saved:
            # Redirect, as for missing answers above: a reload mustn't post the new-proposal form again.
            return RedirectResponse(f"/projects/{project.id}?demographics=required", status_code=303)
        context = _build_detail_context(
            db_session, weave_client, project, actor, demographics_error=str(demographics_error)
        )
        return templates.TemplateResponse(request, "projects/detail.html", context, status_code=409)
    if isinstance(demographics_error, DemographicsCheckUnavailable):
        if saved:
            flash(request, _SAVED_NOT_SUBMITTED, "success")
        return _invalid_state_redirect(db_session, request, project.id, demographics_error)

    revision_id = project.current_revision_id

    def _notify() -> None:
        slack_notify_revision_submitted.defer(revision_id=str(revision_id))

    return _success_redirect(db_session, request, project.id, "Project submitted for review.", after_commit=_notify)


@router.post("/projects/{project_id}/submit", dependencies=[Depends(verify_csrf_token)])
def submit_project(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    stash_access: StashAccess,
    criteria_read: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    # A sync route runs in the thread pool already, so the call to Stash doesn't hold the event loop.
    refusal = _access_refusal(stash_access, _access_url(project, actor))
    return _submit_application(
        request, db_session, actor, weave_client, store, refusal, project, criteria_read=criteria_read == "yes"
    )


@router.post("/projects/{project_id}/submit-completion", dependencies=[Depends(verify_csrf_token)])
def submit_completion(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    stash_access: StashAccess,
):
    project = _get_visible_project(db_session, actor, project_id)
    return _submit_completion(request, db_session, actor, weave_client, store, stash_access, project)


def _submit_completion(
    request: Request,
    db_session: Session,
    actor: Actor,
    weave_client: WeaveClient,
    store: ObjectStore,
    stash_access: AccessChecker,
    project: Project,
    *,
    saved: bool = False,
):
    """Submit the project's completion draft, with every check the submit button has. `saved` says the same request
    just saved it, so a refusal says that nothing typed is lost."""
    membership_error = _enforce_slack_membership(db_session, actor)
    if membership_error is not None:
        db_session.rollback()
        flash(request, f"{_SAVED_NOT_SUBMITTED} {membership_error}" if saved else membership_error, "error")
        return _redirect_to_project(project.id)

    # Before `submit_completion` locks the project row, as for an application.
    refusal = _access_refusal(stash_access, _access_url(project, actor, completion=True))
    answer_errors: dict[str, str] = {}
    try:
        project_service.submit_completion(db_session, actor, project=project)
    except ValidationFailed as exc:
        answer_errors = exc.errors
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    if answer_errors or refusal is not None:
        db_session.rollback()
        if saved:
            flash(request, _SAVED_NOT_SUBMITTED, "error")
        if refusal is not None:
            flash(request, refusal.message, "error")
        if answer_errors:
            flash(request, "Some answers are missing or too long. They're marked below.", "error")
        errors = answer_errors | (refusal.errors if refusal is not None else {})
        context = _edit_context(
            db_session, weave_client, store, actor, project, project.current_revision, errors=errors
        )
        return templates.TemplateResponse(request, "projects/edit.html", context, status_code=422)

    revision_id = project.current_revision_id

    def _notify() -> None:
        slack_notify_revision_submitted.defer(revision_id=str(revision_id))

    return _success_redirect(db_session, request, project.id, "Completion submitted for review.", after_commit=_notify)


@router.post("/projects/{project_id}/amend", dependencies=[Depends(verify_csrf_token)])
def start_amendment(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        project_service.start_amendment(db_session, actor, project=project)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    db_session.commit()
    return RedirectResponse(f"/projects/{project.id}/edit", status_code=303)


@router.post("/projects/{project_id}/complete", dependencies=[Depends(verify_csrf_token)])
def start_completion(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        project_service.start_completion(db_session, actor, project=project)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    db_session.commit()
    return RedirectResponse(f"/projects/{project.id}/edit", status_code=303)


@router.post("/projects/{project_id}/discard-draft", dependencies=[Depends(verify_csrf_token)])
def discard_draft(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
):
    """Throw away an amendment or completion draft (`projects.discard_draft`)."""
    project = _get_visible_project(db_session, actor, project_id)
    try:
        images = project_service.discard_draft(db_session, actor, project=project)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    db_session.commit()
    for key in images:
        # Best effort, as when one image is removed: a leftover file is harmless.
        with contextlib.suppress(StorageError):
            store.delete(key)
    flash(request, "Draft discarded. Your approved project is unchanged.", "success")
    return _redirect_to_project(project.id)


@router.post("/projects/{project_id}/withdraw", dependencies=[Depends(verify_csrf_token)])
def withdraw_project(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    is_self = actor.user.id == project.submitter_id
    try:
        project_service.withdraw(db_session, actor, project=project, reason=reason or None)
    except ValidationFailed as exc:
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors=exc.errors, form="withdraw"
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    def _notify() -> None:
        slack_archive_channel.defer(project_id=str(project.id))
        if not is_self:
            slack_post_admin_override.defer(
                project_id=str(project.id), action="admin_withdraw", actor_sub=actor.user.weave_sub, reason=reason
            )

    return _success_redirect(db_session, request, project.id, "Project withdrawn.", after_commit=_notify)


# --------------------------------------------------------------------------------------------------
# Team: invite, accept or decline, remove or leave (krater.services.teams)
# --------------------------------------------------------------------------------------------------


@router.post("/projects/{project_id}/team", dependencies=[Depends(verify_csrf_token)])
def invite_team_member(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    member: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        teams.invite(db_session, actor, weave_client, project=project, query=member)
    except ValidationFailed as exc:
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors=exc.errors, form="team", posted={"member": member}
        )
    except WeaveUnavailableError:
        db_session.rollback()
        flash(request, "Weave isn't answering, so Krater can't look that person up. Try again shortly.", "error")
        return _redirect_to_project(project.id)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    return _success_redirect(
        db_session, request, project.id, "Invited. They join the team once they accept on their Krater home page."
    )


@router.post("/projects/{project_id}/team/{member_id}/accept", dependencies=[Depends(verify_csrf_token)])
def accept_team_invitation(
    request: Request,
    project_id: uuid.UUID,
    member_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
):
    try:
        member = teams.accept(db_session, actor, weave_client, member_id=member_id)
    except InvalidState as exc:
        project = project_service.get_project(db_session, project_id=project_id)
        return _invalid_state_redirect(db_session, request, project.id, exc)
    return _success_redirect(
        db_session,
        request,
        member.project_id,
        "You're on the team.",
        after_commit=lambda: slack_invite_team.defer(project_id=str(member.project_id)),
    )


@router.post("/projects/{project_id}/team/{member_id}/decline", dependencies=[Depends(verify_csrf_token)])
def decline_team_invitation(
    request: Request,
    project_id: uuid.UUID,
    member_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    try:
        teams.decline(db_session, actor, member_id=member_id)
    except InvalidState as exc:
        project = project_service.get_project(db_session, project_id=project_id)
        return _invalid_state_redirect(db_session, request, project.id, exc)
    db_session.commit()
    flash(request, "Invitation declined.", "success")
    return RedirectResponse("/", status_code=303)


@router.post("/projects/{project_id}/team/{member_id}/remove", dependencies=[Depends(verify_csrf_token)])
def remove_team_member(
    request: Request,
    project_id: uuid.UUID,
    member_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    project = _get_visible_project(db_session, actor, project_id)
    leaving = any(m.id == member_id and m.user_id == actor.user.id for m in project.members)
    try:
        left = teams.remove(db_session, actor, project=project, member_id=member_id)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    def remove_from_channel() -> None:
        if left is not None:
            slack_remove_from_channel.defer(project_id=str(project_id), user_id=str(left))

    if leaving:
        db_session.commit()
        remove_from_channel()
        flash(request, "You left the team.", "success")
        return RedirectResponse("/", status_code=303)
    return _success_redirect(
        db_session, request, project.id, "Removed from the team.", after_commit=remove_from_channel
    )


# --------------------------------------------------------------------------------------------------
# Reviewer action (project-scoped; the review *queue* lives in krater/web/routers/reviews.py)
# --------------------------------------------------------------------------------------------------


def _grant_amount(value: str) -> int | None:
    """The approve forms' "Amount to grant" in cents: blank is the full request. A bad amount is a `ValidationFailed`
    on the field, like the service's own checks."""
    if not value.strip():
        return None
    try:
        return parse_dollars(value)
    except InvalidDollarAmount as exc:
        raise ValidationFailed({"budget_cents": str(exc)}) from exc


def _chosen_providers(form: PostedForm) -> list[str] | None:
    """Where the jobs may run, from an approve form that asked (`_compute_choice.html`): no ticked box is an empty list,
    and a form that didn't ask gives `None`."""
    return [str(name) for name in form.getlist("compute_provider")] if form.get("compute_choice") else None


@router.post("/projects/{project_id}/review", dependencies=[Depends(verify_csrf_token)])
def record_review(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    form: PostedForm,
    decision: Annotated[str, Form()],
    reason: Annotated[str, Form()] = "",
    funding_hold: Annotated[str, Form()] = "",
    budget: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        decision_enum = ReviewDecision(decision)
    except ValueError:
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors={"decision": "Unknown decision."}, form="review"
        )

    revision = project.current_revision
    # The approve and reject forms post here separately; the error goes back to the form it came from.
    error_form = "review_approve" if decision_enum is ReviewDecision.APPROVE else "review"
    try:
        hold = funding_holds.parse(funding_hold)
        project_service.record_review(
            db_session,
            actor,
            revision=revision,
            decision=decision_enum,
            reason=reason or None,
            source=ReviewSource.WEB,
            weave_client=weave_client,
            funding_hold=hold,
            budget_cents=_grant_amount(budget) if decision_enum is ReviewDecision.APPROVE else None,
            compute_providers=_chosen_providers(form) if decision_enum is ReviewDecision.APPROVE else None,
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors,
            form=error_form,
            posted={"reason": reason, "budget": budget, "compute_providers": _chosen_providers(form) or []},
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    revision_id = revision.id

    def _notify() -> None:
        # Both are self-guarding no-ops when they don't apply (still pending / not terminal) -- see
        # `krater.services.slack_notify` -- so it's safe to always defer them after any decision.
        slack_notify_decision.defer(revision_id=str(revision_id))
        slack_archive_channel.defer(project_id=str(project.id))

    message = _decision_message(db_session, project, revision, "Review recorded.")
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


@router.post("/projects/{project_id}/compute-choice", dependencies=[Depends(verify_csrf_token)])
def choose_compute(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    form: PostedForm,
):
    """Where the jobs run of a project whose approval didn't say (`provider_settings.choose_later`)."""
    project = _get_visible_project(db_session, actor, project_id)
    names = [str(name) for name in form.getlist("compute_provider")]
    try:
        provider_settings.choose_later(db_session, actor, project, names)
    except ValidationFailed as exc:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors,
            form="compute_choice",
            posted={"compute_providers": names},
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    return _success_redirect(db_session, request, project.id, "Saved where its jobs may run.")


# --------------------------------------------------------------------------------------------------
# Admin actions
# --------------------------------------------------------------------------------------------------


@router.post("/projects/{project_id}/admin-decide", dependencies=[Depends(verify_csrf_token)])
def admin_decide(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    form: PostedForm,
    decision: Annotated[str, Form()],
    reason: Annotated[str, Form()] = "",
    funding_hold: Annotated[str, Form()] = "",
    budget: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        decision_enum = ReviewDecision(decision)
    except ValueError:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors={"decision": "Unknown decision."},
            form="admin_decide",
        )

    revision = project.current_revision
    try:
        # A hold picked with "Admin reject" means nothing: the select sits on the shared form.
        hold = funding_holds.parse(funding_hold) if decision_enum is ReviewDecision.APPROVE else None
        project_service.admin_decide(
            db_session,
            actor,
            revision=revision,
            decision=decision_enum,
            reason=reason,
            weave_client=weave_client,
            funding_hold=hold,
            # Like the hold, an amount or a choice of compute sent with "Admin reject" means nothing: the fields sit on
            # the shared form.
            budget_cents=_grant_amount(budget) if decision_enum is ReviewDecision.APPROVE else None,
            compute_providers=_chosen_providers(form) if decision_enum is ReviewDecision.APPROVE else None,
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors,
            form="admin_decide",
            posted={"reason": reason, "budget": budget, "compute_providers": _chosen_providers(form) or []},
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    revision_id = revision.id
    action = "admin_approve" if decision_enum is ReviewDecision.APPROVE else "admin_reject"
    notes = []
    if revision.granted_other_amount:
        notes.append(_granted_note(revision))
    if hold:
        notes.append(f"Approved as {funding_holds.LABELS[hold].lower()}: its budget is held.")
    extra = " ".join(notes) or None

    def _notify() -> None:
        slack_notify_decision.defer(revision_id=str(revision_id))
        slack_archive_channel.defer(project_id=str(project.id))
        slack_post_admin_override.defer(
            project_id=str(project.id), action=action, actor_sub=actor.user.weave_sub, reason=reason, extra=extra
        )

    message = _decision_message(db_session, project, revision, "Decision recorded.")
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


@router.post("/projects/{project_id}/admin-funding-hold", dependencies=[Depends(verify_csrf_token)])
def admin_funding_hold(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    funding_hold: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    previous = project.funding_hold
    try:
        hold = funding_holds.parse(funding_hold)
        released = funding_holds.set_hold(
            db_session,
            actor,
            project=project,
            hold=hold,
            reason=reason,
            weave_client=weave_client,
            now=datetime.now(UTC),
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors,
            form="funding_hold",
            posted={"reason": reason},
        )
    except NotAllowed as exc:
        if not actor.is_admin:
            raise
        db_session.rollback()  # the own-project rule: say so on the page
        flash(request, exc.message, "error")
        return _redirect_to_project(project.id)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    action = funding_holds.AUDIT_CLEAR if hold is None else funding_holds.AUDIT_SET
    extra = funding_holds.describe_change(previous, hold)

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id), action=action, actor_sub=actor.user.weave_sub, reason=reason, extra=extra
        )

    if hold is not None:
        message = f"Hold saved: the project is {funding_holds.LABELS[hold].lower()}."
    elif released:
        message = "Hold cleared. The held budget is added."
    elif grants.pending(db_session, project) is not None:
        message = "Hold cleared. The held budget is added once every team member is verified in Weave."
    else:
        message = "Hold cleared."
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


def _parse_ospool_rate(raw: str, errors: dict[str, str]) -> int | None:
    if not raw.strip():
        return None
    try:
        return estimator_form.parse_hourly_rate(raw)
    except ValueError as exc:
        errors["rate"] = str(exc).replace("card-hour", "GPU-hour")
        return None


@router.post("/projects/{project_id}/admin-ospool-grant", dependencies=[Depends(verify_csrf_token)])
def admin_record_ospool_grant(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    ospool_project_name: Annotated[str, Form()] = "",
    counted_from: Annotated[str, Form()] = "",
    gpu_name: Annotated[str, Form()] = "",
    rate: Annotated[str, Form()] = "",
    rate_note: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    if not actor.is_admin:
        raise NotAllowed("Only an admin may record an OSPool grant.")
    posted = {
        "ospool_project_name": ospool_project_name,
        "counted_from": counted_from,
        "gpu_name": gpu_name,
        "rate": rate,
        "rate_note": rate_note,
        "reason": reason,
    }
    errors: dict[str, str] = {}
    rate_microusd = _parse_ospool_rate(rate, errors)
    try:
        counted_from_day = date.fromisoformat(counted_from.strip())
    except ValueError:
        counted_from_day = None  # the service says so, with the form's other problems
    try:
        grant = ospool_grants.record_grant(
            db_session,
            actor,
            project=project,
            ospool_project_name=ospool_project_name,
            counted_from=counted_from_day,
            gpu_name=gpu_name,
            rate_override_microusd=rate_microusd,
            rate_note=rate_note,
            reason=reason,
            weave_client=weave_client,
            now=datetime.now(UTC),
            form_errors=errors,
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors=exc.errors, form="ospool_grant", posted=posted
        )
    except NotAllowed as exc:
        db_session.rollback()  # the own-project rule: say so on the page
        flash(request, exc.message, "error")
        return _redirect_to_project(project.id)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    name, since, rate_line = grant.ospool_project_name, grant.counted_from.isoformat(), ospool_grants.rate_text(grant)

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id),
            action=ospool_grants.AUDIT_RECORD,
            actor_sub=actor.user.weave_sub,
            reason=reason,
            extra=f"OSPool project {name}, usage from {since}, valued at {rate_line}.",
        )

    message = f"OSPool grant recorded. Usage under {name} shows here after the next daily import."
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


@router.post("/projects/{project_id}/admin-ospool-valuation", dependencies=[Depends(verify_csrf_token)])
def admin_ospool_valuation(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    gpu_name: Annotated[str, Form()] = "",
    rate: Annotated[str, Form()] = "",
    rate_note: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change an OSPool grant's valuation.")
    grant = ospool_grants.for_project(db_session, project)
    if grant is None:
        raise NotFound("This project has no OSPool grant.")
    posted = {"gpu_name": gpu_name, "rate": rate, "rate_note": rate_note, "reason": reason}
    errors: dict[str, str] = {}
    rate_microusd = _parse_ospool_rate(rate, errors)
    try:
        ospool_grants.update_valuation(
            db_session,
            actor,
            grant=grant,
            gpu_name=gpu_name,
            rate_override_microusd=rate_microusd,
            rate_note=rate_note,
            reason=reason,
            now=datetime.now(UTC),
            form_errors=errors,
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors=exc.errors, form="ospool_valuation", posted=posted
        )
    except NotAllowed as exc:
        db_session.rollback()  # the own-project rule: say so on the page
        flash(request, exc.message, "error")
        return _redirect_to_project(project.id)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    rate_line = ospool_grants.rate_text(grant)

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id),
            action=ospool_grants.AUDIT_VALUATION,
            actor_sub=actor.user.weave_sub,
            reason=reason,
            extra=f"Usage from now on valued at {rate_line}.",
        )

    message = "Valuation saved. Days already valued keep their price."
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


@router.post("/projects/{project_id}/admin-budget", dependencies=[Depends(verify_csrf_token)])
def admin_adjust_budget(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    amount: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    errors: dict[str, str] = {}
    try:
        amount_cents = parse_dollars(amount, allow_negative=True) if amount.strip() else 0
    except InvalidDollarAmount as exc:
        amount_cents = 0
        errors["amount_cents"] = str(exc)

    if errors:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=errors,
            form="admin_budget",
            posted={"amount": amount, "reason": reason},
        )

    try:
        result = project_service.admin_adjust_budget(
            db_session, actor, project=project, amount_cents=amount_cents, reason=reason, weave_client=weave_client
        )
    except (ValidationFailed, NotAllowed) as exc:
        # An admin's NotAllowed here is the own-project rule, worth showing next to the amount; anyone else's
        # is plain lack of permission.
        if isinstance(exc, NotAllowed) and not actor.is_admin:
            raise
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors if isinstance(exc, ValidationFailed) else {"amount_cents": exc.message},
            form="admin_budget",
            posted={"amount": amount, "reason": reason},
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id),
            action="admin_adjust_budget",
            actor_sub=actor.user.weave_sub,
            reason=reason,
            extra=f"Amount: {amount_cents / 100:+.2f}",
        )

    if not isinstance(result, HeldGrant):
        message = "Budget adjusted."
    elif project.funding_hold is not None:
        message = (
            f"Budget increase held: the project is {funding_holds.LABELS[project.funding_hold].lower()}, "
            "so it's added once an admin clears the hold."
        )
    else:
        message = "Budget increase held until every team member is verified in Weave."
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


@router.post("/projects/{project_id}/admin-reclaim", dependencies=[Depends(verify_csrf_token)])
def admin_reclaim_budget(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    amount: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    errors: dict[str, str] = {}
    try:
        amount_cents = parse_dollars(amount) if amount.strip() else 0
    except InvalidDollarAmount as exc:
        amount_cents = 0
        errors["amount_cents"] = str(exc)

    if errors:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=errors,
            form="admin_reclaim",
            posted={"amount": amount, "reason": reason},
        )

    try:
        project_service.reclaim_budget(db_session, actor, project=project, amount_cents=amount_cents, reason=reason)
    except ValidationFailed as exc:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors,
            form="admin_reclaim",
            posted={"amount": amount, "reason": reason},
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id),
            action="admin_reclaim_budget",
            actor_sub=actor.user.weave_sub,
            reason=reason,
            extra=f"Reclaimed: {amount_cents / 100:.2f}",
        )

    return _success_redirect(db_session, request, project.id, "Budget reclaimed.", after_commit=_notify)


@router.post("/projects/{project_id}/reviewer-notes", dependencies=[Depends(verify_csrf_token)])
def save_reviewer_notes(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    reviewer_notes_text: Annotated[str, Form(alias="reviewer_notes")] = "",
    ospool_notes_text: Annotated[str, Form(alias="ospool_notes")] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        changed = reviewer_notes.update(
            db_session, actor, project, internal=reviewer_notes_text, ospool=ospool_notes_text
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request,
            db_session,
            weave_client,
            project,
            actor,
            errors=exc.errors,
            form="reviewer_notes",
            posted={"reviewer_notes": reviewer_notes_text, "ospool_notes": ospool_notes_text},
        )
    return _success_redirect(
        db_session, request, project.id, "Reviewer notes saved." if changed else "Nothing changed in the notes."
    )


# --------------------------------------------------------------------------------------------------
# Reviewers editing a submitted application (krater.services.application_edits)
# --------------------------------------------------------------------------------------------------


def _application_edit_context(
    project: Project,
    revision: ProjectRevision,
    *,
    values: dict | None = None,
    errors: dict | None = None,
    reason: str = "",
) -> dict:
    if values is None:
        values = application_edits.values_of(project, revision)
        values = {
            **values,
            "links": "\n".join(values["links"]),
            "open_source_blocked": "yes" if values["open_source_blocked"] else "",
        }
    current = project.current_revision
    return {
        "project": project,
        "revision": revision,
        "values": values,
        "errors": errors or {},
        "reason": reason,
        "reason_max": application_edits.REASON_MAX_CHARS,
        "summary_max": project_service.SUMMARY_MAX_CHARS,
        "word_limits": project_service.WORD_LIMITS,
        "max_links": project_service.MAX_LINKS,
        # The team's open draft, if any: the edit carries into it where they haven't changed the answer themselves.
        "team_draft": current
        if current is not None and current is not revision and current.submitted_at is None
        else None,
    }


def _application_editable(request: Request, db_session: Session, actor: Actor, project_id: uuid.UUID):
    """`(project, revision)` when `actor` may edit the project's submitted application now; else `(project, None)`
    after a flash."""
    project = _get_visible_project(db_session, actor, project_id)
    if not application_edits.can_edit(actor, project):
        raise NotAllowed("Only a reviewer or an admin who isn't on the team may edit its application.")
    revision = application_edits.target_revision(db_session, project)
    if revision is None:
        flash(request, "This project hasn't submitted an application yet, so there's nothing to edit.", "error")
    return project, revision


@router.get("/projects/{project_id}/application/edit")
def edit_application_form(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
):
    project, revision = _application_editable(request, db_session, actor, project_id)
    if revision is None:
        return _redirect_to_project(project.id)
    context = _application_edit_context(project, revision)
    return templates.TemplateResponse(request, "projects/application_edit.html", context)


@router.post("/projects/{project_id}/application/edit", dependencies=[Depends(verify_csrf_token)])
def edit_application(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    form: PostedForm,
):
    project, revision = _application_editable(request, db_session, actor, project_id)
    if revision is None:
        return _redirect_to_project(project.id)
    values = {field: str(form.get(field, "")) for field in application_edits.FIELDS}
    reason = str(form.get("reason", ""))
    posted = {
        **values,
        "links": application_form.link_lines(values["links"]),
        "open_source_blocked": values["open_source_blocked"] == "yes",
    }
    try:
        edited = application_edits.edit(db_session, actor, project, posted=posted, reason=reason)
    except ValidationFailed as exc:
        db_session.rollback()
        context = _application_edit_context(project, revision, values=values, errors=exc.errors, reason=reason)
        return templates.TemplateResponse(request, "projects/application_edit.html", context, status_code=422)
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    if not edited.fields:
        flash(request, "Nothing changed in the application.", "info")
        return _redirect_to_project(project.id)

    change = application_edits.describe(edited)
    clean_reason = reason.strip()

    def _notify() -> None:
        slack_post_application_edit.defer(
            project_id=str(project.id), actor_sub=actor.user.weave_sub, change=change, reason=clean_reason
        )

    message = (
        f"Application saved: revision {edited.revision.number} changed. The team is told in the project's channel."
    )
    if edited.draft_fields:
        message += " Their open draft takes the change too."
    return _success_redirect(db_session, request, project.id, message, after_commit=_notify)


@router.post("/projects/{project_id}/admin-hourly-cap", dependencies=[Depends(verify_csrf_token)])
def admin_set_hourly_cap(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    amount: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    project = _get_visible_project(db_session, actor, project_id)
    posted = {"amount": amount, "reason": reason}
    # Blank means "back to the default cap".
    cap_cents: int | None = None
    if amount.strip():
        try:
            cap_cents = parse_dollars(amount)
        except InvalidDollarAmount as exc:
            return _detail_with_errors(
                request,
                db_session,
                weave_client,
                project,
                actor,
                errors={"cap_cents": str(exc)},
                form="admin_hourly_cap",
                posted=posted,
            )

    default_cap_cents = get_settings().compute_max_hourly_cost_cents
    try:
        project_service.set_hourly_cost_cap(
            db_session, actor, project=project, cap_cents=cap_cents, default_cap_cents=default_cap_cents, reason=reason
        )
    except (ValidationFailed, NotAllowed) as exc:
        # As with the budget form: an admin's NotAllowed is the own-project rule, shown by the field.
        if isinstance(exc, NotAllowed) and not actor.is_admin:
            raise
        db_session.rollback()
        errors = exc.errors if isinstance(exc, ValidationFailed) else {"cap_cents": exc.message}
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors=errors, form="admin_hourly_cap", posted=posted
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)

    new_cap = format_cents(cap_cents if cap_cents is not None else default_cap_cents)
    described = f"{new_cap}/hour" + (" (the default)" if cap_cents is None else "")

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id),
            action="admin_set_hourly_cap",
            actor_sub=actor.user.weave_sub,
            reason=reason,
            extra=f"Hourly cap per launch: {described}",
        )

    return _success_redirect(db_session, request, project.id, f"Hourly cap set to {described}.", after_commit=_notify)


def _number_text(value: float | int | None) -> str:
    if value is None:
        return ""
    # `:g` rounds to 6 digits: keep every digit when it would, so the form gives back exactly the number it shows.
    text = f"{value:g}"
    return text if float(text) == value else repr(value)


def _compute_inputs(revision: ProjectRevision | None) -> dict[str, str]:
    """The compute form's fields: only an admin's change fills one, as blank is the team's own value."""
    inputs: dict[str, str] = {}
    for _, adjusted, prefix in compute_requests.ESTIMATES:
        change = (getattr(revision, adjusted) if revision is not None else None) or {}
        inputs[f"{prefix}_gpu"] = change.get("accelerator_name") or ""
        inputs[f"{prefix}_gpu_count"] = _number_text(change.get("accelerator_count"))
        # 0 cores is how a CPU-only estimate made a GPU is stored, not a number the admin typed.
        inputs[f"{prefix}_cpu_cores"] = _number_text(change.get("cpu_cores") or None)
        inputs[f"{prefix}_memory_gb"] = _number_text(change.get("memory_gb"))
        inputs[f"{prefix}_instances"] = _number_text(change.get("instances"))
        inputs[f"{prefix}_machines"] = _number_text(change.get("machines"))
        inputs[f"{prefix}_hours"] = _number_text(change.get("hours"))
    return inputs


def _parse_number(text: str) -> Decimal | None:
    """A number from the form: blank is `None` (the team's own). Raises `ValueError` for anything not finite."""
    if not text.strip():
        return None
    value = Decimal(text.strip())
    if not value.is_finite():
        raise ValueError(text)
    return value


def _parse_ask(form: dict[str, str], prefix: str, errors: dict[str, str]) -> compute_requests.AskChange:
    values: dict = {"accelerator_name": form.get(f"{prefix}_gpu", "").strip() or None}
    for key, field, whole in (
        ("accelerator_count", f"{prefix}_gpu_count", True),
        ("cpu_cores", f"{prefix}_cpu_cores", True),
        ("memory_gb", f"{prefix}_memory_gb", False),
        ("instances", f"{prefix}_instances", True),
        ("machines", f"{prefix}_machines", True),
        ("hours", f"{prefix}_hours", False),
    ):
        try:
            number = _parse_number(form.get(field, ""))
        except (ArithmeticError, ValueError):
            errors[field] = "Enter a number, such as 40 or 12.5." if not whole else "Enter a whole number."
            continue
        # Every limit is far under a billion: refuse a bigger number before `int()` spends minutes building it.
        if number is not None and number.adjusted() > 9:
            errors[field] = "That number is too large."
            continue
        if number is not None and whole and number != number.to_integral_value():
            errors[field] = "Enter a whole number."
            continue
        values[key] = None if number is None else (int(number) if whole else float(number))
    return compute_requests.AskChange(**values)


@router.post("/projects/{project_id}/admin-compute", dependencies=[Depends(verify_csrf_token)])
def admin_adjust_compute(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    form: PostedForm,
):
    project = _get_visible_project(db_session, actor, project_id)
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change the compute a team asked for.")
    posted = {field: str(form.get(field, "")) for field in (*_compute_inputs(None), "reason")}
    errors: dict[str, str] = {}
    poc = _parse_ask(posted, "poc", errors)
    full = _parse_ask(posted, "full", errors)
    try:
        if errors:
            raise ValidationFailed(errors)
        changed = compute_requests.adjust_compute(
            db_session, actor, project, poc=poc, full=full, reason=posted["reason"]
        )
    except ValidationFailed as exc:
        return _detail_with_errors(
            request, db_session, weave_client, project, actor, errors=exc.errors, form="admin_compute", posted=posted
        )
    except InvalidState as exc:
        return _invalid_state_redirect(db_session, request, project.id, exc)
    if not changed:
        return _success_redirect(db_session, request, project.id, "Nothing changed in the compute.")

    revision = compute_requests.revision_for(project)
    described = "; ".join(
        f"{label}: {compute_requests.ask_text(ask)}"
        for label, ask in (("Proof of concept", revision.poc_ask), ("Finished product", revision.full_ask))
        if ask is not None
    )
    reason = posted["reason"].strip()

    def _notify() -> None:
        slack_post_admin_override.defer(
            project_id=str(project.id),
            action="admin_adjust_compute",
            actor_sub=actor.user.weave_sub,
            reason=reason,
            extra=f"Compute requested now: {described}",
        )

    return _success_redirect(db_session, request, project.id, f"Compute changed. {described}.", after_commit=_notify)


_COMPLETION_FIELDS = ("title", "repo_url", "write_up", "demo_url", "links", "tags")


def _gallery_preview(
    request: Request,
    db_session: Session,
    weave_client: WeaveClient,
    store: ObjectStore,
    actor: Actor,
    project_id: uuid.UUID,
    values: dict[str, str] | None,
):
    """The gallery's list card and page for this project, from `values` (the form's unsaved fields) or, with
    none, the draft as saved; the images are always the draft's. Saves nothing. The project's team only, while it
    has a completion draft."""
    project, draft = _editable(request, db_session, actor, project_id)
    if draft is None or draft.kind is not RevisionKind.COMPLETION:
        if draft is not None:
            flash(request, "Only a completion has a gallery page to preview.", "error")
        return _redirect_to_project(project.id)
    unsaved = values is not None
    values = values if unsaved else _completion_values(project, draft)
    # The gallery only ever links to checked links, so the preview doesn't show one it would refuse to save.
    bad_links = project_service.link_errors(repo_url=values["repo_url"], demo_url=values["demo_url"])
    team, unnamed = public_team(db_session, weave_client, project)
    return templates.TemplateResponse(
        request,
        "gallery/preview.html",
        {
            "back_url": f"/projects/{project.id}/edit",
            "published_when": "once its completion is approved",
            "unsaved": unsaved,
            "title": values["title"].strip(),
            "summary": draft.summary,
            "tags": parse_tags(values["tags"]),
            "demo_url": None if "demo_url" in bad_links else values["demo_url"].strip() or None,
            "repo_url": None if "repo_url" in bad_links else values["repo_url"].strip() or None,
            "image_url": primary_image_url(store, draft),
            "write_up": values["write_up"],
            "spend_cents": budget_service.latest_spend_cents(db_session, project),
            "team": team,
            "unnamed": unnamed,
        },
    )


@router.post("/projects/{project_id}/gallery-preview", dependencies=[Depends(verify_csrf_token)])
def gallery_preview(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    form: PostedForm,
):
    """The completion form's "Preview in the gallery" button, which posts the unsaved fields to a new tab."""
    values = {key: str(form.get(key, "")) for key in _COMPLETION_FIELDS}
    return _gallery_preview(request, db_session, weave_client, store, actor, project_id, values)


@router.get("/projects/{project_id}/gallery-preview")
def gallery_preview_saved(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
):
    """The same preview of the draft as saved: for a browser that opens the button's new tab without its form
    (some embedded browsers do), and for a link."""
    return _gallery_preview(request, db_session, weave_client, store, actor, project_id, None)


@router.get("/projects/{project_id}/images/{name}")
def project_image(
    request: Request,
    project_id: uuid.UUID,
    name: str,
    db_session: Annotated[Session, Depends(get_session)],
    weave_client: Weave,
    store: Annotated[ObjectStore, Depends(get_object_store)],
    user: Annotated[User | None, Depends(current_user)],
):
    """An image the final write-up shows (`krater.services.screenshots.HOSTED_IMAGE_PATH`): a redirect to a
    short-lived storage URL. Anyone may see a completed project's, as the gallery is public; until then only
    people who may see the project. Anything else is a 404, signed in or not, so an image's existence doesn't
    leak."""
    project = project_service.get_project(db_session, project_id=project_id)
    revision = project.current_revision
    key = screenshot_service.find_image_key(revision, name)
    if key is None:
        raise NotFound("No such image.")
    if project.status is not ProjectStatus.COMPLETED:
        if user is None:
            raise NotFound("No such image.")
        try:
            actor = user_service.authorize(db_session, weave_client, user, fresh=False)
        except (NotAMember, WeaveUnavailableError) as exc:
            raise NotFound("No such image.") from exc
        _get_visible_project(db_session, actor, project_id)
    response = RedirectResponse(store.presign_download(key), status_code=307)
    # Shorter than the storage URL lives, so a cached redirect never points at an expired one. Private: a
    # draft's image must not sit in a shared cache.
    response.headers["Cache-Control"] = "private, max-age=600"
    return response


# --------------------------------------------------------------------------------------------------
# Images (completion draft only): the primary image and the write-up's inline images
# (`krater.services.screenshots`). Presign/confirm are called by the edit page's upload widgets
# (krater/web/static/js/screenshot-upload.js) via `fetch`, and return JSON rather than a redirect.
# Remove is a plain CSRF-protected form post, so it works with JavaScript disabled; the widgets send it with
# `Accept: application/json` to get JSON back instead, so the page (and its unsaved edits) stays.
# --------------------------------------------------------------------------------------------------


@router.post("/projects/{project_id}/screenshots/presign", dependencies=[Depends(verify_csrf_token)])
def presign_screenshot(
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
    content_type: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = screenshot_service.PRIMARY,
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        upload = screenshot_service.presign_screenshot(
            db_session, actor, project=project, content_type=content_type, store=store, role=role
        )
    except ValidationFailed as exc:
        return JSONResponse({"errors": exc.errors}, status_code=422)
    except InvalidState as exc:
        return JSONResponse({"errors": {"screenshot": exc.message}}, status_code=409)
    return JSONResponse({"key": upload.key, "url": upload.post.url, "fields": upload.post.fields})


@router.post("/projects/{project_id}/screenshots/confirm", dependencies=[Depends(verify_csrf_token)])
def confirm_screenshot(
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
    key: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = screenshot_service.PRIMARY,
):
    project = _get_visible_project(db_session, actor, project_id)
    try:
        screenshot_service.confirm_screenshot(db_session, actor, project=project, key=key, store=store, role=role)
    except ValidationFailed as exc:
        db_session.rollback()
        return JSONResponse({"errors": exc.errors}, status_code=422)
    except InvalidState as exc:
        db_session.rollback()
        return JSONResponse({"errors": {"screenshot": exc.message}}, status_code=409)
    db_session.commit()
    return JSONResponse(_image_entry(store, project, key))


@router.post("/projects/{project_id}/screenshots/{key:path}/delete", dependencies=[Depends(verify_csrf_token)])
def delete_screenshot(
    request: Request,
    project_id: uuid.UUID,
    key: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
):
    project = _get_visible_project(db_session, actor, project_id)
    wants_json = request.headers.get("accept", "").startswith("application/json")
    try:
        screenshot_service.remove_screenshot(db_session, actor, project=project, key=key, store=store)
    except InvalidState as exc:
        if wants_json:
            db_session.rollback()
            return JSONResponse({"errors": {"screenshot": exc.message}}, status_code=409)
        return _invalid_state_redirect(db_session, request, project.id, exc)
    db_session.commit()
    if wants_json:
        return JSONResponse({"removed": key})
    flash(request, "Image removed.", "success")
    return RedirectResponse(f"/projects/{project.id}/edit", status_code=303)


__all__ = ["router"]
