"""The project lifecycle: drafts, submission, amendments, completion, review decisions, admin
overrides, withdrawal, and read models for the UI.

See `docs/SPEC.md` ("Proposal & review workflow", "Completion flow & public gallery", "Budget
handling", "Admin overrides") for the rules this module implements.

Revision lifecycle, in brief: a revision with `submitted_at is None` is a *draft*, edited in place.
`Project.current_revision_id` always points at the newest revision (draft or submitted). Submitting a
draft freezes it (`submitted_at` set) and puts it up for review; its `outcome` stays `pending` until a
review decision (or an admin override) resolves it to `approved`/`rejected`. A project has at most one
draft revision at a time.

When a revision is **rejected**, this module immediately opens the next draft revision for the
submitter (a copy of the rejected one) as part of the rejection effect -- except for a rejected
*amendment*, where nothing else changes and the project simply keeps its current approved ceiling and
scope (see `docs/SPEC.md` "Amend"). To try again, the submitter calls `start_amendment` again.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from types import EllipsisType
from urllib.parse import urlparse

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from krater.models import (
    ApprovalStage,
    AuditEvent,
    BudgetEntry,
    BudgetEntryKind,
    DraftReminder,
    FundingHold,
    HeldGrant,
    Project,
    ProjectMember,
    ProjectRevision,
    ProjectStatus,
    Review,
    ReviewDecision,
    ReviewSource,
    RevisionKind,
    RevisionOutcome,
)
from krater.services import (
    approval_policy,
    audit,
    budget,
    compute_requests,
    compute_watch,
    grants,
    private_keys,
    provider_settings,
    quilt_events,
    result_archive,
    stash_archives,
    stash_follows,
    teams,
)
from krater.services.actor import Actor
from krater.services.budget import format_cents
from krater.services.errors import DraftChanged, InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.weave import WeaveClient

#: "Are you doing this as part of a contest or with the help of a professor?"
AFFILIATIONS = ("none", "contest", "professor", "both")
#: Word limits on the application's long answers, checked on submit (drafts may run over while being written).
WORD_LIMITS = {"experience": 300, "write_up": 500}
SUMMARY_MAX_CHARS = 300

#: The application's answers that carry over from one revision to the next (amendments, reopened drafts).
_ANSWER_FIELDS = (
    "summary",
    "experience",
    "write_up",
    "affiliation",
    "affiliation_detail",
    "compute_use",
    "training_data",
    "open_source_blocked",
    "open_source_obstacles",
    "budget_requested_cents",
    "budget_estimate",
    "full_budget_cents",
    "full_budget_estimate",
    "links",
    # An admin's change to the compute (`krater.services.compute_requests`) stays until the team changes that estimate.
    "estimate_adjusted",
    "full_estimate_adjusted",
)


def word_count(text: str) -> int:
    """Words as the form's live counter counts them: runs of non-space characters."""
    return len(text.split())


def _answers_of(revision: ProjectRevision) -> dict:
    answers = {field: getattr(revision, field) for field in _ANSWER_FIELDS}
    answers["links"] = list(answers["links"])  # its own list, so editing the draft never touches the revision
    return answers


_TERMINAL_STATUSES = (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN)


def _lock_project(session: Session, project: Project) -> Project:
    """Take a row lock (`SELECT ... FOR UPDATE`) on `project` for the rest of this transaction, and make
    sure its in-memory attributes (and anything reachable through a relationship, e.g.
    `project.current_revision`) reflect the row as of *this* lock, not whatever was loaded before it.

    Every state-changing function in this module calls this first, before any of its own checks. Two
    concurrent calls acting on the same project -- most importantly, two reviewers both approving the
    same revision at once -- otherwise both read the project in its pre-approval state, both see the
    policy as freshly satisfied, and both apply the approval effect (double budget entries, a doubled
    completion reclaim, ...): the `reviews` unique constraint stops a literal duplicate `Review` row,
    but nothing stopped two *different* reviewers' concurrent approvals from each independently
    satisfying the policy and each running `_apply_approve`. Serializing on this lock means the second
    caller blocks until the first commits, then re-reads the now-updated project/revision and its own
    validation (e.g. "is the revision still `pending`?") fails the way a strictly-later call always
    would have.

    Flushes first: `session.expire()` on a *dirty* object discards its unflushed in-memory changes
    rather than persisting them (that's simply what expiring means), so any pending edit made directly
    on `project` before this call -- callers do that here and there, e.g. setting `slack_channel_id` --
    must reach the database before it's safe to expire. `session.expire(project)` then marks every
    attribute -- columns and relationships alike -- stale; the `with_for_update` refresh that follows
    reloads the columns under the lock, while relationships (like `current_revision`) stay expired until
    next accessed, so they lazy-load fresh data keyed off the just-reloaded foreign keys rather than
    serving a relationship object cached from before the lock. A revision that this session already holds is found in
    memory then, not read again, so the project's revisions are reloaded too: whether an amendment was submitted
    meanwhile shows only on the revision, as its project stays `approved`.
    """
    session.flush()
    session.expire(project)
    session.refresh(project, with_for_update=True)
    session.scalars(
        sa.select(ProjectRevision)
        .where(ProjectRevision.project_id == project.id)
        .execution_options(populate_existing=True)
    ).all()
    return project


# --------------------------------------------------------------------------------------------------
# Create and edit
# --------------------------------------------------------------------------------------------------


MAX_URL_LENGTH = 2048


def clean_url(field: str, value: str | None) -> str | None:
    """Validate a user-supplied link that will be rendered as an `href`, including on the public gallery.

    Only absolute http(s) URLs are allowed: anything else (`javascript:`, `data:`, relative paths) would let a
    submitter put script in front of every gallery visitor. Blank means "no link".
    """
    if value is None or not value.strip():
        return None
    value = value.strip()
    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
    except ValueError:  # a host whose characters normalize to a separator, or an unclosed IPv6 bracket
        raise ValidationFailed({field: "Enter a full http:// or https:// URL."}) from None
    if (
        parsed.scheme not in ("http", "https")
        or not hostname
        or len(value) > MAX_URL_LENGTH
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise ValidationFailed({field: "Enter a full http:// or https:// URL."})
    if "@" in parsed.netloc:
        # A user name or password in the link would reach the gallery's links and Stash's copy.
        raise ValidationFailed({field: "Leave the user name and password out of the link."})
    return value


#: The most "other links" (slides, a paper, a video) one revision carries.
MAX_LINKS = 10


def clean_links(values: list[str]) -> list[str]:
    """The revision's other links: each one checked like `clean_url`, blanks and repeats dropped, in order, at most
    `MAX_LINKS`. `ValidationFailed` keyed `links` names the first bad one."""
    private_keys.refuse({"links": values})  # before the message below, which quotes the line it refuses
    links: list[str] = []
    for value in values:
        try:
            url = clean_url("links", value)
        except ValidationFailed as exc:
            message = exc.errors["links"]
            if message.startswith("Enter a full"):
                message = "not a full http:// or https:// URL."
            raise ValidationFailed({"links": f"{value.strip()[:100]}: {message}"}) from None
        if url is not None and url not in links:
            links.append(url)
    if len(links) > MAX_LINKS:
        raise ValidationFailed({"links": f"Give {MAX_LINKS} links at most."})
    return links


def link_errors(**links: str | None) -> dict[str, str]:
    """Field name -> message for each of `links` that `create_project`/`update_draft` would refuse, so a form
    can show every problem at once instead of the service stopping at the first bad link."""
    errors: dict[str, str] = {}
    for field, value in links.items():
        try:
            clean_url(field, value)
        except ValidationFailed as exc:
            errors.update(exc.errors)
    return errors


def create_project(
    session: Session,
    actor: Actor,
    *,
    title: str = "",
    write_up: str = "",
    budget_requested_cents: int = 0,
    repo_url: str | None = None,
    **answers,
) -> Project:
    """Start a new project as a draft, owned by `actor`. Ganymede members only.

    Creates the `Project` (status `draft`) and its revision 1 (`kind=proposal`, unsubmitted, i.e. a
    draft). Fields may be left at their empty defaults and filled in later via `update_draft`; nothing
    is validated until `submit`. `answers` are the application's other answers, as `update_draft` takes them.
    """
    if not actor.is_member:
        raise NotAllowed("Only Ganymede members may create a project.")

    private_keys.refuse({"title": title, "write_up": write_up})  # `update_draft` checks the rest
    repo_url = clean_url("repo_url", repo_url)
    project = Project(title=title, submitter_id=actor.user.id, status=ProjectStatus.DRAFT, repo_url=repo_url)
    session.add(project)
    session.flush()

    revision = ProjectRevision(
        project_id=project.id,
        number=1,
        kind=RevisionKind.PROPOSAL,
        write_up=write_up,
        budget_requested_cents=budget_requested_cents,
        submitted_at=None,
        outcome=RevisionOutcome.PENDING,
    )
    session.add(revision)
    session.flush()

    project.current_revision = revision
    session.flush()
    if answers:
        update_draft(session, actor, project=project, **answers)
    return project


def update_draft(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    title: str | None = None,
    repo_url: str | None = None,
    summary: str | None = None,
    experience: str | None = None,
    write_up: str | None = None,
    affiliation: str | None = None,
    affiliation_detail: str | None = None,
    compute_use: str | None = None,
    training_data: str | None = None,
    open_source_blocked: bool | None = None,
    open_source_obstacles: str | None = None,
    criteria_read: bool | None = None,
    budget_requested_cents: int | None = None,
    budget_estimate: dict | None | EllipsisType = ...,
    full_budget_cents: int | None | EllipsisType = ...,
    full_budget_estimate: dict | None | EllipsisType = ...,
    demo_url: str | None = None,
    links: list[str] | None = None,
    screenshot_keys: list[str] | None = None,
    tags: list[str] | None = None,
    expected_version: str | None = None,
) -> Project:
    """Edit the project's current draft revision in place. The project's team only.

    `expected_version` is the `draft_version` the editor started from: `DraftChanged` is raised, and nothing saved,
    if someone else has changed the draft since. `None` saves whatever happened meanwhile.

    `title`/`repo_url` live on `Project`; every other field lives on the draft revision. Only fields
    passed (non-`None`) are changed; the two estimates and `full_budget_cents` can be cleared, so for them only a
    field left out (`...`) is unchanged. Estimates are `BudgetEstimate.as_dict()`, always computed by the server.
    `affiliation` must be one of `AFFILIATIONS`. Raises `InvalidState` if there's no draft to edit right now (the
    current revision has already been submitted -- call `start_amendment`/`start_completion` first, or
    wait for a review decision to open the next draft).
    """
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may edit it.")

    # Without the lock, a save that races a teammate's submit would change the application reviewers already have.
    _lock_project(session, project)
    draft = project.current_revision
    if draft is not None:
        session.refresh(draft)
    if draft is None or draft.submitted_at is not None:
        raise InvalidState("This project has no draft to edit right now.")
    # A project withdrawn (or completed) with a draft still open keeps it as history, not as something to edit.
    if project.status in _TERMINAL_STATUSES:
        raise InvalidState(f"This project is {project.status.value}, so its draft can't be edited.")
    if expected_version is not None and expected_version != draft_version(project, draft):
        raise DraftChanged(
            "Someone else on your team changed this draft while you were editing it, so your changes aren't saved yet."
        )

    apply_answers(
        project,
        draft,
        title=title,
        repo_url=repo_url,
        summary=summary,
        experience=experience,
        write_up=write_up,
        affiliation=affiliation,
        affiliation_detail=affiliation_detail,
        compute_use=compute_use,
        training_data=training_data,
        open_source_blocked=open_source_blocked,
        open_source_obstacles=open_source_obstacles,
        criteria_read=criteria_read,
        budget_requested_cents=budget_requested_cents,
        budget_estimate=budget_estimate,
        full_budget_cents=full_budget_cents,
        full_budget_estimate=full_budget_estimate,
        demo_url=demo_url,
        links=links,
        screenshot_keys=screenshot_keys,
        tags=tags,
    )
    draft.edited_at = datetime.now(UTC)  # a save that changes nothing counts too: the team is still at it
    session.flush()
    return project


def draft_version(project: Project, draft: ProjectRevision) -> str:
    """A short fingerprint of what the edit form holds for `draft`, for `update_draft`'s `expected_version`. Images are
    left out: they're saved on their own as they upload."""
    held = {
        **_answers_of(draft),
        "id": draft.id,
        "title": project.title,
        "repo_url": project.repo_url,
        "demo_url": draft.demo_url,
        "tags": list(draft.tags),
    }
    return hashlib.sha256(json.dumps(held, sort_keys=True, default=str).encode()).hexdigest()[:16]


def discard_draft(session: Session, actor: Actor, *, project: Project) -> list[str]:
    """Throw away an approved project's unsubmitted amendment or completion draft, which puts the project back as it
    was before the draft was started. The project's team only. Returns the storage keys of the draft's own images, for
    the caller to delete once this is committed.

    A draft that follows a rejection (`changes_requested`, `completion_changes_requested`) can't be discarded: the
    project is waiting for it."""
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may discard its draft.")

    _lock_project(session, project)
    draft = project.current_revision
    if draft is None or draft.submitted_at is not None or project.status is not ProjectStatus.APPROVED:
        raise InvalidState("This project has no draft to discard.")
    before = session.scalars(
        sa.select(ProjectRevision)
        .where(ProjectRevision.project_id == project.id, ProjectRevision.id != draft.id)
        .order_by(ProjectRevision.number.desc())
        .limit(1)
    ).one()
    images = [*draft.screenshot_keys, *draft.image_keys]
    project.current_revision = before
    session.flush()
    session.execute(sa.delete(DraftReminder).where(DraftReminder.revision_id == draft.id))
    session.delete(draft)
    session.flush()
    session.expire(project, ["revisions"])
    return images


def apply_answers(
    project: Project,
    revision: ProjectRevision,
    *,
    title: str | None = None,
    repo_url: str | None = None,
    summary: str | None = None,
    experience: str | None = None,
    write_up: str | None = None,
    affiliation: str | None = None,
    affiliation_detail: str | None = None,
    compute_use: str | None = None,
    training_data: str | None = None,
    open_source_blocked: bool | None = None,
    open_source_obstacles: str | None = None,
    criteria_read: bool | None = None,
    budget_requested_cents: int | None = None,
    budget_estimate: dict | None | EllipsisType = ...,
    full_budget_cents: int | None | EllipsisType = ...,
    full_budget_estimate: dict | None | EllipsisType = ...,
    demo_url: str | None = None,
    links: list[str] | None = None,
    screenshot_keys: list[str] | None = None,
    tags: list[str] | None = None,
) -> None:
    """Set the application's answers on `revision` (and the title and repository link on `project`): the rules of
    `update_draft`, without its checks of who may and when. `team_edits` uses it on an application in review."""
    if summary is not None and len(summary) > SUMMARY_MAX_CHARS:
        raise ValidationFailed({"summary": f"Keep it to one sentence: {SUMMARY_MAX_CHARS} characters at most."})
    private_keys.refuse(
        {
            "title": title,
            "summary": summary,
            "experience": experience,
            "write_up": write_up,
            "affiliation_detail": affiliation_detail,
            "compute_use": compute_use,
            "training_data": training_data,
            "open_source_obstacles": open_source_obstacles,
            "tags": tags,
        }
    )
    if title is not None:
        project.title = title
    if repo_url is not None:
        project.repo_url = clean_url("repo_url", repo_url)
    if affiliation is not None and affiliation not in AFFILIATIONS:
        raise ValidationFailed({"affiliation": "Choose one of the answers."})
    for field, value in (
        ("summary", summary),
        ("experience", experience),
        ("write_up", write_up),
        ("affiliation", affiliation),
        ("affiliation_detail", affiliation_detail),
        ("compute_use", compute_use),
        ("training_data", training_data),
        ("open_source_blocked", open_source_blocked),
        ("open_source_obstacles", open_source_obstacles),
        ("budget_requested_cents", budget_requested_cents),
    ):
        if value is not None:
            setattr(revision, field, value)
    if not revision.open_source_blocked:
        revision.open_source_obstacles = ""  # only asked while the answer is yes
    if criteria_read is not None:
        if not criteria_read:
            revision.criteria_read_at = None
        elif revision.criteria_read_at is None:
            revision.criteria_read_at = datetime.now(UTC)
    # The team asking for another machine or other hours replaces an admin's change to that estimate. Saving the form
    # again prices it again, so only what the team chose counts.
    for field, adjusted, value in (
        ("budget_estimate", "estimate_adjusted", budget_estimate),
        ("full_budget_estimate", "full_estimate_adjusted", full_budget_estimate),
    ):
        ask = compute_requests.estimate_ask
        if value is not ... and ask(value) != ask(getattr(revision, field)):
            setattr(revision, adjusted, None)
    for field, value in (
        ("budget_estimate", budget_estimate),
        ("full_budget_cents", full_budget_cents),
        ("full_budget_estimate", full_budget_estimate),
    ):
        if value is not ...:
            setattr(revision, field, value)
    if demo_url is not None:
        revision.demo_url = clean_url("demo_url", demo_url)
    if links is not None:
        revision.links = clean_links(links)
    if screenshot_keys is not None:
        revision.screenshot_keys = list(screenshot_keys)
    if tags is not None:
        revision.tags = list(tags)


# --------------------------------------------------------------------------------------------------
# Submit
# --------------------------------------------------------------------------------------------------


def waiting_application(project: Project) -> ProjectRevision | None:
    """The proposal or amendment draft `submit` would take now, by its state alone, or `None`: a proposal of a project
    in `draft` or `changes_requested`, or an amendment of an approved one."""
    draft = project.current_revision
    if draft is None or draft.submitted_at is not None:
        return None
    if draft.kind is RevisionKind.AMENDMENT:
        return draft if project.status is ProjectStatus.APPROVED else None
    if draft.kind is RevisionKind.PROPOSAL:
        return draft if project.status in (ProjectStatus.DRAFT, ProjectStatus.CHANGES_REQUESTED) else None
    return None


def may_submit(project: Project, actor: Actor, *, completion: bool = False) -> bool:
    """Whether `submit` (or `submit_completion`, with `completion`) would get past its team and state checks now,
    without the lock. A cheap guard before a costly check, such as the repository access check in Stash: the submit
    itself checks again under the lock."""
    if not teams.on_team(project, actor.user.id):
        return False
    if not completion:
        return waiting_application(project) is not None
    draft = project.current_revision
    return (
        draft is not None
        and draft.submitted_at is None
        and draft.kind is RevisionKind.COMPLETION
        and project.status in (ProjectStatus.APPROVED, ProjectStatus.COMPLETION_CHANGES_REQUESTED)
    )


def submit(session: Session, actor: Actor, *, project: Project, criteria_read: bool | None = None) -> Project:
    """Submit the project's draft `proposal`/`amendment` revision for review. The project's team only.

    Validates the whole application (`application_errors`; `ValidationFailed` otherwise). Freezes the draft
    (`submitted_at` set) and marks any other revision of this project still `pending` as `superseded` -- only the
    just-submitted revision's reviews count from here on. A `proposal` draft must come from status
    `draft`/`changes_requested`, and moves the project to `pending_review`. An `amendment` draft must come from
    status `approved`, and leaves the project `approved` (it's already reviewable while the approval stands).
    `InvalidState` otherwise.

    `criteria_read` is the submit form's "I've read the Ganymede Submission Criteria" box (`None` leaves the draft's
    answer as `update_draft` set it); it's required.

    Use `submit_completion` for a completion revision -- calling this on one raises `InvalidState`.
    """
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may submit it.")

    _lock_project(session, project)
    draft = project.current_revision
    if draft is None or draft.submitted_at is not None:
        raise InvalidState("This project has no draft to submit.")
    if draft.kind is RevisionKind.COMPLETION:
        raise InvalidState("Use submit_completion to submit a completion revision.")
    if draft.kind is RevisionKind.AMENDMENT:
        if project.status is not ProjectStatus.APPROVED:
            raise InvalidState(f"Cannot submit an amendment from status {project.status.value!r}.")
    elif project.status not in (ProjectStatus.DRAFT, ProjectStatus.CHANGES_REQUESTED):
        raise InvalidState(f"Cannot submit a proposal from status {project.status.value!r}.")

    if criteria_read is not None:
        draft.criteria_read_at = datetime.now(UTC) if criteria_read else None
    errors = application_errors(project, draft)
    if errors:
        raise ValidationFailed(errors)

    draft.submitted_at = datetime.now(UTC)
    _supersede_pending_revisions(session, project, exclude=draft.id)

    if draft.kind is RevisionKind.PROPOSAL:
        project.status = ProjectStatus.PENDING_REVIEW
    # `amendment`: the project stays `approved` while the amendment is reviewed.

    session.flush()
    quilt_events.sync_project(session, project)
    stash_archives.sync_project(session, project)
    # An amendment says the team still works on the project: renew the follow (to its new repository, if it moved).
    stash_follows.sync(session, project, renew=draft.kind is RevisionKind.AMENDMENT)
    return project


def application_errors(project: Project, draft: ProjectRevision) -> dict[str, str]:
    """What's missing or too long in a proposal or amendment draft, by form field. Empty when it can be submitted.

    Every question needs an answer. Both compute estimates need a card and hours (`budget_estimate`,
    `full_budget_estimate`); the proof of concept also needs a requested amount above zero. The applicant must have
    ticked that they've read the Submission Criteria (`criteria_read_at`) on this draft.
    """
    errors: dict[str, str] = {}
    required = {
        "title": (project.title, "Give the project a name."),
        "summary": (draft.summary, "Describe the project in one sentence."),
        "experience": (draft.experience, "Tell reviewers who you are and what experience you have."),
        "write_up": (draft.write_up, "Explain the project."),
        "compute_use": (draft.compute_use, "Say how you'll use the compute."),
        "training_data": (draft.training_data, "Say where your training data comes from."),
    }
    for field, (value, message) in required.items():
        if not value.strip():
            errors[field] = message
    for field, limit in WORD_LIMITS.items():
        count = word_count(getattr(draft, field))
        if count > limit:
            errors[field] = f"{count} words: keep it to {limit}."
    if draft.affiliation not in AFFILIATIONS:
        errors["affiliation"] = "Choose one of the answers."
    elif draft.affiliation != "none" and not draft.affiliation_detail.strip():
        errors["affiliation_detail"] = "Name the contest or professor."
    if draft.open_source_blocked and not draft.open_source_obstacles.strip():
        errors["open_source_obstacles"] = "Say what would stop you open-sourcing it."
    if not draft.budget_estimate:
        errors["poc_gpu"] = "Choose the card and hours a proof of concept needs."
    if draft.budget_requested_cents <= 0:
        errors["poc_budget"] = "Requested budget must be greater than zero."
    if not draft.full_budget_estimate:
        errors["full_gpu"] = "Choose the card and hours the finished product needs (a rough guess is fine)."
    if draft.criteria_read_at is None:
        errors["criteria_read"] = "Read the Ganymede Submission Criteria, then tick the box."
    return errors


def _supersede_pending_revisions(session: Session, project: Project, *, exclude: uuid.UUID | None = None) -> None:
    """Mark every `pending` revision of `project` (other than `exclude`, if given) as `superseded`.

    On a submit there is normally none left to mark, but only the current revision's reviews may ever count
    (docs/SPEC.md: "a new revision marks earlier pending ones as superseded")."""
    stmt = sa.select(ProjectRevision).where(
        ProjectRevision.project_id == project.id,
        ProjectRevision.outcome == RevisionOutcome.PENDING,
    )
    if exclude is not None:
        stmt = stmt.where(ProjectRevision.id != exclude)
    for revision in session.scalars(stmt):
        revision.outcome = RevisionOutcome.SUPERSEDED
    session.flush()


def _next_revision_number(session: Session, project: Project) -> int:
    current_max = session.scalar(
        sa.select(sa.func.max(ProjectRevision.number)).where(ProjectRevision.project_id == project.id)
    )
    return int(current_max or 0) + 1


# --------------------------------------------------------------------------------------------------
# Amendments
# --------------------------------------------------------------------------------------------------


def start_amendment(session: Session, actor: Actor, *, project: Project) -> ProjectRevision:
    """Open a new draft `amendment` revision on an `approved` project. Submitter only.

    The draft is copied from the project's approved revision (every answer, and both estimates). Its "what you
    need now" estimate starts as the finished product's, and its requested total as the budget approved so far
    (`grants.committed_cents`, which counts a held grant) plus that, ready for the team to edit via `update_draft`.
    Raises `InvalidState` if the project isn't `approved`, if it already has an unsubmitted draft or an amendment in
    review, or if a grant is held for the team's verification (a funding hold doesn't stop it).
    """
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may amend it.")

    _lock_project(session, project)
    if project.status is not ProjectStatus.APPROVED:
        raise InvalidState("Amendments can only be started on an approved project.")

    _ensure_no_draft_in_progress(project)
    if amendment_in_review(project):
        # A second would supersede the one reviewers are reading (a top-up request is one too).
        raise InvalidState("This project already has an amendment or top-up in review: wait for its decision first.")
    if project.funding_hold is None or not grants.replaceable(grants.pending(session, project)):
        # A grant held for the team's verification is released by Weave clearing the team, soon; a funding hold can
        # last as long as a funder takes, so the team can amend meanwhile (`grants.replace_pending` on approval). An
        # admin increase held is the admin's decision, not the approval's, so it isn't replaced: it waits.
        grants.require_none_pending(session, project)

    approved = project.approved_revision
    if approved is None:
        raise InvalidState("This project has no approved revision to amend.")

    answers = _answers_of(approved)
    if approved.full_budget_estimate:
        # The next stage is usually the finished product: start from its estimate, on top of what's approved.
        extra = approved.full_budget_cents or approved.full_budget_estimate["total_cents"]
        answers["budget_estimate"] = approved.full_budget_estimate
        # The team's own estimate: an admin's change to the finished product stays on the finished product, and the
        # proof of concept's was for the old proof of concept.
        answers["estimate_adjusted"] = None
        answers["budget_requested_cents"] = grants.committed_cents(session, project) + extra
    draft = ProjectRevision(
        project_id=project.id,
        number=_next_revision_number(session, project),
        kind=RevisionKind.AMENDMENT,
        **answers,
        submitted_at=None,
        outcome=RevisionOutcome.PENDING,
    )
    session.add(draft)
    session.flush()
    project.current_revision = draft
    session.flush()
    return draft


def amendment_in_review(project: Project) -> bool:
    """Whether the project's newest revision is a submitted amendment (or top-up request) still awaiting a decision."""
    current = project.current_revision
    return (
        current is not None
        and current.kind is RevisionKind.AMENDMENT
        and current.submitted_at is not None
        and current.outcome is RevisionOutcome.PENDING
    )


def _ensure_no_draft_in_progress(project: Project) -> None:
    current = project.current_revision
    if current is not None and current.submitted_at is None:
        raise InvalidState("This project already has a draft in progress.")


# --------------------------------------------------------------------------------------------------
# Completion
# --------------------------------------------------------------------------------------------------


def start_completion(session: Session, actor: Actor, *, project: Project) -> ProjectRevision:
    """Open a new draft `completion` revision on an `approved` project. Submitter only.

    The application's answers start out copied from the approved revision; the
    completion-only fields (`demo_url`, `screenshot_keys`, `image_keys`, `tags`) start empty
    for the submitter to fill in via `update_draft` before calling `submit_completion`. Raises
    `InvalidState` if the project isn't `approved`, or already has an unsubmitted draft or an amendment in review.
    """
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may submit it for completion.")

    _lock_project(session, project)
    if project.status is not ProjectStatus.APPROVED:
        raise InvalidState("Completion can only be started on an approved project.")

    _ensure_no_draft_in_progress(project)
    if amendment_in_review(project):
        # Submitting the completion moves the project on, and the amendment could never be decided.
        raise InvalidState("This project has an amendment or top-up in review: wait for its decision first.")

    approved = project.approved_revision
    if approved is None:
        raise InvalidState("This project has no approved revision to complete.")

    draft = ProjectRevision(
        project_id=project.id,
        number=_next_revision_number(session, project),
        kind=RevisionKind.COMPLETION,
        **_answers_of(approved),
        submitted_at=None,
        outcome=RevisionOutcome.PENDING,
    )
    session.add(draft)
    session.flush()
    project.current_revision = draft
    session.flush()
    return draft


def submit_completion(session: Session, actor: Actor, *, project: Project) -> Project:
    """Submit the project's draft completion revision for review. Submitter only.

    Validates a non-empty write-up (`ValidationFailed` otherwise). Freezes the draft and moves the
    project to `pending_completion_review`. Valid from `approved` (first completion attempt) or
    `completion_changes_requested` (after a completion reject reopened a draft).
    """
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may submit its completion.")

    _lock_project(session, project)
    draft = project.current_revision
    if draft is None or draft.submitted_at is not None or draft.kind is not RevisionKind.COMPLETION:
        raise InvalidState("This project has no completion draft to submit.")
    if project.status not in (ProjectStatus.APPROVED, ProjectStatus.COMPLETION_CHANGES_REQUESTED):
        raise InvalidState(f"Cannot submit completion from status {project.status.value!r}.")

    if not draft.write_up.strip():
        raise ValidationFailed({"write_up": "Write-up is required."})

    draft.submitted_at = datetime.now(UTC)
    _supersede_pending_revisions(session, project, exclude=draft.id)
    project.status = ProjectStatus.PENDING_COMPLETION_REVIEW

    session.flush()
    quilt_events.sync_project(session, project)
    stash_archives.sync_project(session, project)
    stash_follows.sync(session, project)
    return project


# --------------------------------------------------------------------------------------------------
# Reviews
# --------------------------------------------------------------------------------------------------


def _expected_project_status(revision: ProjectRevision) -> ProjectStatus:
    """The single `ProjectStatus` a `pending`, submitted revision's stage may be decided under.

    A `proposal` is only reviewable while the project is `pending_review`; an `amendment` while it's
    `approved` (SPEC.md: it stays approved and reviewable while the amendment is pending); a
    `completion` only while `pending_completion_review`. Anything else -- including the terminal
    `withdrawn`/`completed` statuses, or a status left behind by some other in-flight revision -- means
    this revision's outcome no longer matches the project it's attached to, and must not be decided.
    """
    stage = approval_policy.stage_for(revision)
    if stage is ApprovalStage.COMPLETION:
        return ProjectStatus.PENDING_COMPLETION_REVIEW
    if revision.kind is RevisionKind.AMENDMENT:
        return ProjectStatus.APPROVED
    return ProjectStatus.PENDING_REVIEW


def _require_project_matches_revision_stage(project: Project, revision: ProjectRevision) -> None:
    """Guard against deciding a revision whose project has moved on -- most importantly, a project
    that's been withdrawn (or completed) out from under a still-`pending` revision (see `withdraw`'s
    docstring): without this, `record_review`/`admin_decide` only checked the *revision*, never the
    *project*, so an approval recorded (or replayed, e.g. from Slack) after withdrawal could resurrect
    it as `approved` and re-grant its budget."""
    expected = _expected_project_status(revision)
    if project.status is not expected:
        raise InvalidState(
            f"Cannot decide this revision while the project is {project.status.value!r} (expected {expected.value!r})."
        )


def _has_existing_review(session: Session, *, revision_id: uuid.UUID, reviewer_id: uuid.UUID) -> bool:
    """Whether `reviewer_id` already has a `Review` recorded against `revision_id`.

    A plain SELECT, split out so it's easy to simulate the race the `reviews` unique constraint (and
    the `IntegrityError` handling in `record_review`) guards against: two concurrent requests that both
    call this and both see `False` before either has inserted its row.
    """
    return (
        session.scalar(sa.select(Review.id).where(Review.revision_id == revision_id, Review.reviewer_id == reviewer_id))
        is not None
    )


def record_review(
    session: Session,
    actor: Actor,
    *,
    revision: ProjectRevision,
    decision: ReviewDecision,
    reason: str | None = None,
    source: ReviewSource,
    weave_client: WeaveClient,
    funding_hold: FundingHold | None = None,
    budget_cents: int | None = None,
    compute_providers: list[str] | None = None,
) -> Review:
    """Record a reviewer's decision on `revision`, then apply its effect if the decision resolves it.

    Reviewers only, and only on the project's current, submitted, still-`pending` revision. Rejects
    self-review: `actor` may not lead the project, be on its team or be invited to it (`teams.has_conflict`). One
    review per reviewer per revision. `reason` is required when `decision` is `reject`.

    Snapshots `actor.groups` onto `Review.reviewer_groups`. A `reject` rejects the revision immediately
    (see module docstring for what that opens up next); an `approve` applies the revision's approval
    effect only once `approval_policy.is_satisfied` says the policy is now met -- otherwise the revision
    just stays `pending` with one more recorded approval.

    Approval doesn't wait for the team's verification in Weave. The budget it grants does: it's written to the ledger
    only once Weave clears every team member, and is held until then (`krater.services.grants`).

    `funding_hold` (an approval of a proposal or amendment only) asks for the project to be approved but held
    (`krater.services.funding_holds`). It's kept on the review, so it applies once the approval policy is met even
    if a later approval (from Slack, say) doesn't ask again.

    `budget_cents` (an approval of a proposal or amendment only) grants another amount than the revision asks for,
    less or more: the proof of concept's budget, or the amendment's new total. `reason` is then required, and the team
    sees it. `None`, or the full request, grants the request. Kept on the review: the approval grants the lowest amount
    any approval chose (one with no amount chose the request), and an amount above the request also counts toward the
    approval policy's budget tiers (`approval_policy.applicable_policies`).

    `compute_providers` (an approval of a proposal only) is where the project's jobs may run, saved at once
    (`provider_settings.choose_at_approval`). `None` is no choice, as from Slack: the approval
    counts, and the project runs nothing until a reviewer or admin chooses (`provider_settings.choose_later`).
    """
    project = revision.project

    if not actor.is_reviewer:
        raise NotAllowed("Only reviewers may record a review decision.")
    if teams.has_conflict(project, actor.user.id):
        raise NotAllowed("You cannot review your own project: you lead it, or are on or invited to its team.")

    _lock_project(session, project)
    session.refresh(revision)

    if project.current_revision_id != revision.id:
        raise InvalidState("Only the project's current revision can be reviewed.")
    if revision.submitted_at is None:
        raise InvalidState("Cannot review a draft revision.")
    if revision.outcome is not RevisionOutcome.PENDING:
        raise InvalidState("This revision has already been decided.")
    _require_project_matches_revision_stage(project, revision)

    if _has_existing_review(session, revision_id=revision.id, reviewer_id=actor.user.id):
        raise InvalidState("You have already reviewed this revision.")

    if decision is ReviewDecision.REJECT and not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required to reject."})
    _check_funding_hold(revision, decision, funding_hold)
    budget_cents = _check_budget(session, revision, decision, budget_cents, reason)
    _check_compute_providers(actor, revision, decision, compute_providers)

    review = Review(
        revision_id=revision.id,
        reviewer_id=actor.user.id,
        decision=decision,
        reason=reason,
        source=source,
        reviewer_groups=sorted(actor.groups),
        funding_hold=funding_hold,
        budget_cents=budget_cents,
    )
    session.add(review)
    try:
        # A SAVEPOINT around just the insert: two concurrent requests (a double-click, a retried Slack
        # action) can both pass the `_has_existing_review` check above before either has inserted its
        # row. The `reviews` unique constraint is what actually stops the second one; this turns the
        # resulting `IntegrityError` into the same friendly `InvalidState` the pre-check normally gives,
        # without aborting the whole transaction the caller is relying on to commit.
        with session.begin_nested():
            session.flush()
    except IntegrityError as exc:
        raise InvalidState("You have already reviewed this revision.") from exc

    # Before the approval is applied: saving it reads the project again, which would undo a change not yet written.
    provider_settings.choose_at_approval(session, actor, project, compute_providers)
    if decision is ReviewDecision.REJECT:
        _apply_reject(session, revision)
    elif approval_policy.is_satisfied(session, revision):
        _apply_approve(session, actor, revision, weave_client=weave_client)

    quilt_events.sync_project(session, project)
    stash_follows.sync(session, project)  # an approval starts the follow, a completion stops it
    return review


def _check_funding_hold(revision: ProjectRevision, decision: ReviewDecision, hold: FundingHold | None) -> None:
    """A funding hold goes only with approving a proposal or an amendment: those are what grant budget."""
    if hold is None:
        return
    if decision is not ReviewDecision.APPROVE:
        raise ValidationFailed({"funding_hold": "A funding hold goes with an approval."})
    if approval_policy.stage_for(revision) is ApprovalStage.COMPLETION:
        raise ValidationFailed({"funding_hold": "A completion grants no budget, so it can't be held."})


def _check_compute_providers(
    actor: Actor, revision: ProjectRevision, decision: ReviewDecision, names: list[str] | None
) -> None:
    """Where a project's jobs run is chosen with the approval of its proposal. Later, its compute settings change it."""
    if names is None:
        return
    if decision is not ReviewDecision.APPROVE or approval_policy.stage_for(revision) is ApprovalStage.COMPLETION:
        raise ValidationFailed({"compute_providers": "Where the jobs run is chosen when you approve a proposal."})
    if revision.kind is not RevisionKind.PROPOSAL:
        raise ValidationFailed({"compute_providers": "Change where its jobs run in the project's compute settings."})
    provider_settings.check_choice(actor, names)


def _check_budget(
    session: Session, revision: ProjectRevision, decision: ReviewDecision, amount: int | None, reason: str | None
) -> int | None:
    """Check an approver's choice to grant another amount than `revision` asks for, less or more, and return it as
    stored: `None` for the full request. Only an approval of a proposal or an amendment that raises the ceiling grants
    budget, so only those can grant another amount. An amendment granted in part still raises the ceiling: approving it
    for no more than today's is a rejection. Another amount needs a reason, which the team sees."""
    if amount is None or amount == revision.budget_requested_cents:
        return None
    if decision is not ReviewDecision.APPROVE:
        raise ValidationFailed({"budget_cents": "An amount to grant goes with an approval."})
    if approval_policy.stage_for(revision) is ApprovalStage.COMPLETION:
        raise ValidationFailed({"budget_cents": "A completion grants no budget."})
    if amount <= 0:
        raise ValidationFailed({"budget_cents": "Enter an amount above zero."})
    if revision.kind is RevisionKind.AMENDMENT:
        ceiling = grants.committed_cents(session, revision.project)
        if revision.budget_requested_cents <= ceiling:
            raise ValidationFailed({"budget_cents": "This amendment doesn't add budget, so it's approved as asked."})
        if amount <= ceiling:
            now = format_cents(ceiling)
            raise ValidationFailed(
                {"budget_cents": f"Enter a new total above the {now} approved now, or reject the amendment."}
            )
    if not (reason and reason.strip()):
        which = "more" if amount > revision.budget_requested_cents else "less"
        raise ValidationFailed({"reason": f"Say why you're granting {which} than they asked for. The team sees it."})
    return amount


def _granted_cents(session: Session, revision: ProjectRevision, chosen: int | None) -> int:
    """What approving `revision` funds: the admin override's `chosen` amount, else the lowest amount any approval of
    the revision chose, where an approval with no amount (Slack's button, a blank field) chose the request. So more
    than the request is granted only when every counting approval chose more."""
    if chosen is not None:
        return chosen
    lowest = session.scalar(
        sa.select(sa.func.min(sa.func.coalesce(Review.budget_cents, revision.budget_requested_cents))).where(
            Review.revision_id == revision.id,
            Review.decision == ReviewDecision.APPROVE,
            # As in `approval_policy`: a reviewer who has since joined (or been invited to) the team no longer counts.
            Review.reviewer_id.not_in(teams.conflict_user_ids(revision.project)),
        )
    )
    return revision.budget_requested_cents if lowest is None else lowest


def _requested_hold(session: Session, revision: ProjectRevision) -> FundingHold | None:
    """The funding hold the revision's approvals asked for: the latest one that asked."""
    return session.scalar(
        sa.select(Review.funding_hold)
        .where(
            Review.revision_id == revision.id,
            Review.decision == ReviewDecision.APPROVE,
            Review.funding_hold.is_not(None),
        )
        .order_by(Review.created_at.desc())
        .limit(1)
    )


def _apply_reject(session: Session, revision: ProjectRevision) -> None:
    """Apply the effect of a revision being rejected (by a reviewer or an admin override)."""
    revision.outcome = RevisionOutcome.REJECTED
    revision.decided_at = datetime.now(UTC)
    project = revision.project
    stage = approval_policy.stage_for(revision)

    if stage is ApprovalStage.COMPLETION:
        project.status = ProjectStatus.COMPLETION_CHANGES_REQUESTED
        _open_next_draft(session, revision)
    elif revision.kind is RevisionKind.AMENDMENT:
        pass  # "the project stays approved... if it's rejected, nothing changes" (SPEC.md "Amend").
    else:
        project.status = ProjectStatus.CHANGES_REQUESTED
        _open_next_draft(session, revision)

    session.flush()


def _apply_approve(
    session: Session,
    actor: Actor,
    revision: ProjectRevision,
    *,
    weave_client: WeaveClient,
    funding_hold: FundingHold | None = None,
    budget_cents: int | None = None,
) -> None:
    """Apply the effect of a revision being approved (by policy satisfaction or an admin override).

    A proposal approval, and an amendment approval that raises the ceiling, grant budget through `grants.grant`:
    written now if Weave clears the team, held until it does otherwise. The approval itself goes through either way.
    A completion approval reclaims budget and cancels any held grant. A funding hold (the admin's, or one a reviewer
    asked for) is set before the grant, so the grant is held whatever the team's verification.

    The amount granted is the admin override's `budget_cents`, else the lowest any approval chose, else the request
    (`_granted_cents`). Another amount than the request, lower or higher, is kept on the revision
    (`budget_approved_cents`) for the ledger, the pages and Slack.

    A proposal approved with no choice of where its jobs run leaves the project with nowhere to run them, until somebody
    chooses (`provider_settings.start_without_choice`).
    """
    project = revision.project
    stage = approval_policy.stage_for(revision)

    revision.outcome = RevisionOutcome.APPROVED
    revision.decided_at = datetime.now(UTC)
    if stage is not ApprovalStage.COMPLETION:
        hold = funding_hold or _requested_hold(session, revision)
        if hold is not None:
            project.funding_hold = hold
        granted = _granted_cents(session, revision, budget_cents)
        committed = grants.committed_cents(session, project)
        if revision.kind is RevisionKind.AMENDMENT and revision.budget_requested_cents > committed:
            # Checked against the budget approved so far when it was chosen; never let a part-approval cut it.
            granted = max(granted, committed)
        revision.budget_approved_cents = granted if granted != revision.budget_requested_cents else None

    if stage is ApprovalStage.COMPLETION:
        project.status = ProjectStatus.COMPLETED
        project.finished_at = datetime.now(UTC)
        compute_watch.schedule_file_deletion(session, project, finished_at=project.finished_at)
        result_archive.request(session, project)
        grants.cancel_pending(
            session, project, actor=actor, reason="The project was completed before its team was verified."
        )
        unspent = budget.remaining_cents(session, project)
        if unspent > 0:
            budget.add_entry(
                session,
                project=project,
                kind=BudgetEntryKind.RECLAIM,
                amount_cents=-unspent,
                actor=actor,
                reason="Unspent budget reclaimed on completion.",
                revision=revision,
            )
    elif revision.kind is RevisionKind.AMENDMENT and grants.partner_funded(session, project):
        # A partner grant funds it (docs/SPEC.md "OSPool grants"): the amendment changes the application, never the
        # ledger, so Quilt sets no money aside for it.
        project.approved_revision_id = revision.id
    elif revision.kind is RevisionKind.AMENDMENT:
        project.approved_revision_id = revision.id
        delta = revision.approved_budget_cents - budget.ceiling_cents(session, project)
        held = grants.pending(session, project)
        if held is not None and not grants.replaceable(held):
            # An admin increase held while this amendment was in review: its total may have been chosen without it, and
            # replacing the hold would drop the admin's increase, so not until that hold is released.
            grants.require_none_pending(session, project)
        if held is not None:
            # Approved while the approval's grant is held (a funding hold, which may have been cleared since while the
            # team still waits on verification): the new total replaces the hold, so there's still only one.
            grants.replace_pending(
                session,
                weave_client,
                project=project,
                total_cents=revision.approved_budget_cents,
                actor=actor,
                revision=revision,
            )
        elif delta > 0:
            grants.grant(
                session,
                weave_client,
                project=project,
                kind=BudgetEntryKind.AMENDMENT,
                amount_cents=delta,
                actor=actor,
                revision=revision,
            )
        else:  # a cut grants nothing, so it never waits
            budget.add_entry(
                session,
                project=project,
                kind=BudgetEntryKind.AMENDMENT,
                amount_cents=delta,
                actor=actor,
                revision=revision,
            )
        # Status stays `approved`; it never left.
    else:  # proposal
        project.status = ProjectStatus.APPROVED
        project.approved_revision_id = revision.id
        session.flush()
        provider_settings.start_without_choice(session, project)
        grants.grant(
            session,
            weave_client,
            project=project,
            kind=BudgetEntryKind.INITIAL_APPROVAL,
            amount_cents=revision.approved_budget_cents,
            actor=actor,
            revision=revision,
        )

    session.flush()


def _open_next_draft(session: Session, rejected: ProjectRevision) -> ProjectRevision:
    """Open the next draft revision after `rejected`, copied from it, as the project's current one."""
    project = rejected.project
    draft = ProjectRevision(
        project_id=project.id,
        number=_next_revision_number(session, project),
        kind=rejected.kind,
        **_answers_of(rejected),
        demo_url=rejected.demo_url,
        screenshot_keys=list(rejected.screenshot_keys),
        # The write-up names these by path, so the next draft keeps them or its images would 404.
        image_keys=list(rejected.image_keys),
        tags=list(rejected.tags),
        submitted_at=None,
        outcome=RevisionOutcome.PENDING,
    )
    session.add(draft)
    session.flush()
    project.current_revision = draft
    session.flush()
    return draft


# --------------------------------------------------------------------------------------------------
# Admin actions
# --------------------------------------------------------------------------------------------------


_OWN_PROJECT_MESSAGE = (
    "Admins can't decide, add budget to, or raise the hourly cap of a project they lead or are on the team of "
    "(or invited to). Ask another admin."
)


def _is_own_project(actor: Actor, project: Project) -> bool:
    """Whether `actor` leads `project`, is on its team, or is invited to it (`teams.has_conflict`)."""
    return teams.has_conflict(project, actor.user.id)


def admin_decisions(session: Session, project: Project) -> dict[uuid.UUID, list[AuditEvent]]:
    """The admin overrides that decided `project`'s revisions, by revision. An override is no `Review`, so the page
    has to ask for these too, or the team would never read there why an admin sent its application back."""
    events = session.scalars(
        sa.select(AuditEvent)
        .where(AuditEvent.project_id == project.id, AuditEvent.action.in_(("admin_approve", "admin_reject")))
        .order_by(AuditEvent.created_at)
    )
    decided: dict[uuid.UUID, list[AuditEvent]] = {}
    for event in events:
        decided.setdefault(uuid.UUID(event.payload["revision_id"]), []).append(event)
    return decided


def admin_decide(
    session: Session,
    actor: Actor,
    *,
    revision: ProjectRevision,
    decision: ReviewDecision,
    reason: str,
    weave_client: WeaveClient,
    funding_hold: FundingHold | None = None,
    budget_cents: int | None = None,
    compute_providers: list[str] | None = None,
) -> ProjectRevision:
    """Admin override: decide `revision` directly, bypassing `ApprovalPolicy`.

    Admin only, and never on the admin's own project (`NotAllowed` if they lead it, are on its team or are
    invited to it): otherwise an admin could approve and fund their own proposal with no other
    sign-off. `reason` is required regardless of `decision`. Applies the same approve/reject effect
    as a policy-satisfying reviewer decision would (see `record_review`), and writes an `AuditEvent`.
    Still requires `revision` to be the project's current, submitted, still-`pending` revision.

    The override bypasses the approval policy, not verification: the budget an approval grants is held until Weave
    clears the team (`krater.services.grants`). `funding_hold` approves it but holds the budget, as for
    `record_review`, and `budget_cents` grants another amount than asked for, less or more, as for `record_review` (it
    wins over any amount a reviewer's approval chose). The audit event records the amount and the request.
    `compute_providers` is where the project's jobs may run, as for `record_review`.
    """
    if not actor.is_admin:
        raise NotAllowed("Only an admin may override a review decision.")
    project = revision.project
    if teams.has_conflict(project, actor.user.id):
        raise NotAllowed(_OWN_PROJECT_MESSAGE)
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})

    _lock_project(session, project)
    session.refresh(revision)

    if project.current_revision_id != revision.id:
        raise InvalidState("Only the project's current revision can be decided.")
    if revision.submitted_at is None:
        raise InvalidState("Cannot decide a draft revision.")
    if revision.outcome is not RevisionOutcome.PENDING:
        raise InvalidState("This revision has already been decided.")
    _require_project_matches_revision_stage(project, revision)
    _check_funding_hold(revision, decision, funding_hold)
    chosen = _check_budget(session, revision, decision, budget_cents, reason)
    if chosen is None and budget_cents is not None and decision is ReviewDecision.APPROVE:
        # The admin chose the full request on purpose: it wins over a lower amount a reviewer chose.
        chosen = revision.budget_requested_cents
    budget_cents = chosen
    _check_compute_providers(actor, revision, decision, compute_providers)
    provider_settings.choose_at_approval(session, actor, project, compute_providers)

    if decision is ReviewDecision.REJECT:
        _apply_reject(session, revision)
        action = "admin_reject"
    else:
        _apply_approve(
            session, actor, revision, weave_client=weave_client, funding_hold=funding_hold, budget_cents=budget_cents
        )
        action = "admin_approve"

    payload = {"revision_id": str(revision.id), "decision": decision.value}
    if funding_hold is not None:
        payload["funding_hold"] = funding_hold.value
    if revision.budget_approved_cents is not None:
        payload["budget_cents"] = revision.budget_approved_cents
        payload["requested_cents"] = revision.budget_requested_cents
    audit.record(
        session,
        actor,
        action,
        project=project,
        payload=payload,
        reason=reason,
    )
    quilt_events.sync_project(session, project)
    stash_follows.sync(session, project)  # an approval starts the follow, a completion stops it
    return revision


def admin_adjust_budget(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    amount_cents: int,
    reason: str,
    weave_client: WeaveClient,
) -> BudgetEntry | HeldGrant:
    """Admin override: adjust a project's budget ceiling by a signed amount. Admin only.

    Only on an `approved` or `pending_completion_review` project. `reason` is required. Raises
    `ValidationFailed` if `amount_cents` is zero or would take the ceiling below the spend
    (`_require_spend_floor`), and `NotAllowed` for an increase on the admin's own project (see `admin_decide`; a
    cut is fine). Writes an `AuditEvent`. Like an approval's, an increase is held until Weave clears the team
    (`krater.services.grants`), and returns the `HeldGrant` then. Refused (`InvalidState`) while an earlier grant
    is held.
    """
    if not actor.is_admin:
        raise NotAllowed("Only an admin may adjust a project's budget.")
    if amount_cents > 0 and _is_own_project(actor, project):
        raise NotAllowed(_OWN_PROJECT_MESSAGE)
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    if amount_cents == 0:
        raise ValidationFailed({"amount_cents": "Enter an amount other than zero."})

    _lock_project(session, project)
    if project.status not in (ProjectStatus.APPROVED, ProjectStatus.PENDING_COMPLETION_REVIEW):
        raise InvalidState("Budget can only be adjusted on an approved or pending-completion project.")

    if amount_cents < 0:
        _require_spend_floor(session, project, cut_cents=-amount_cents)
    grants.require_none_pending(session, project)

    if amount_cents > 0:
        granted = grants.grant(
            session,
            weave_client,
            project=project,
            kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
            amount_cents=amount_cents,
            actor=actor,
            reason=reason,
        )
        entry = granted.entry or granted.held
    else:
        entry = budget.add_entry(
            session,
            project=project,
            kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
            amount_cents=amount_cents,
            actor=actor,
            reason=reason,
        )
    audit.record(
        session, actor, "admin_adjust_budget", project=project, payload={"amount_cents": amount_cents}, reason=reason
    )
    quilt_events.sync_project(session, project)
    return entry


def _require_spend_floor(session: Session, project: Project, *, cut_cents: int) -> None:
    """Refuse an admin cut that would take the ceiling below what the project has already spent (its latest spend
    estimate): spent money can't come back, and Quilt can't release more than is still committed. At most
    `ceiling - spend` is unspent, and that is all a cut or reclaim can take. Cutting into what running machines expect
    to spend is allowed: the scheduler stops them when the spend reaches the new ceiling."""
    ceiling = budget.ceiling_cents(session, project)
    spent = budget.latest_spend_cents(session, project)
    if ceiling - cut_cents >= spent:
        return
    unspent = max(0, ceiling - spent)
    if unspent == 0:
        message = (
            f"Nothing is unspent: the project has spent {format_cents(spent)} of its {format_cents(ceiling)} budget."
        )
    else:
        message = (
            f"At most {format_cents(unspent)} is unspent: the project has spent {format_cents(spent)} of its "
            f"{format_cents(ceiling)} budget, and spent money can't be taken back."
        )
    raise ValidationFailed({"amount_cents": message})


def reclaim_budget(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    amount_cents: int,
    reason: str,
) -> BudgetEntry:
    """Admin override: reclaim unspent budget from a project's ceiling. Admin only.

    `amount_cents` is the positive amount to reclaim; it's recorded as a negative ledger entry.
    `reason` is required. Raises `ValidationFailed` if `amount_cents` isn't positive, or would take the
    ceiling below the spend (`_require_spend_floor`). Writes an `AuditEvent`.
    """
    if not actor.is_admin:
        raise NotAllowed("Only an admin may reclaim budget.")
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    if amount_cents <= 0:
        raise ValidationFailed({"amount_cents": "The amount to reclaim must be greater than zero."})

    _lock_project(session, project)
    grants.require_none_pending(session, project)
    _require_spend_floor(session, project, cut_cents=amount_cents)

    entry = budget.add_entry(
        session, project=project, kind=BudgetEntryKind.RECLAIM, amount_cents=-amount_cents, actor=actor, reason=reason
    )
    audit.record(
        session, actor, "admin_reclaim_budget", project=project, payload={"amount_cents": amount_cents}, reason=reason
    )
    quilt_events.sync_project(session, project)
    return entry


def set_hourly_cost_cap(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    cap_cents: int | None,
    default_cap_cents: int,
    reason: str,
) -> Project:
    """Admin override: set `project`'s own hourly price cap for rented machines, or clear it (`None`) so
    it uses the global default, `default_cap_cents`. Admin only; `reason` is required.

    Raises `ValidationFailed` for a cap that isn't positive (budget and withdrawal are how launches get
    blocked), `InvalidState` on a finished project, and `NotAllowed` for an admin raising the cap on their
    own project (see `admin_decide`). "Raising" compares the caps that actually apply, so clearing an
    override below the default counts too. Writes an `AuditEvent` with both effective caps.
    """
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change a project's hourly cap.")
    if cap_cents is not None and cap_cents <= 0:
        raise ValidationFailed({"cap_cents": "Enter an hourly cap above zero, or leave it blank for the default."})

    old_effective = project.max_hourly_cost_cents if project.max_hourly_cost_cents is not None else default_cap_cents
    new_effective = cap_cents if cap_cents is not None else default_cap_cents
    if new_effective > old_effective and _is_own_project(actor, project):
        raise NotAllowed(_OWN_PROJECT_MESSAGE)
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})

    _lock_project(session, project)
    if project.status in _TERMINAL_STATUSES:
        raise InvalidState(f"Cannot change the hourly cap of a project that is already {project.status.value!r}.")

    project.max_hourly_cost_cents = cap_cents
    audit.record(
        session,
        actor,
        "admin_set_hourly_cap",
        project=project,
        payload={"old_cap_cents": old_effective, "new_cap_cents": new_effective, "uses_default": cap_cents is None},
        reason=reason,
    )
    session.flush()
    return project


# --------------------------------------------------------------------------------------------------
# Withdraw
# --------------------------------------------------------------------------------------------------


def withdraw(session: Session, actor: Actor, *, project: Project, reason: str | None = None) -> Project:
    """Withdraw `project`, by its submitter or an admin, from any non-terminal state.

    Reclaims whatever budget remains (`ceiling - latest spend`, if positive) as a negative ledger
    entry. `reason` is required when an admin withdraws someone else's project (and an `AuditEvent` is
    written in that case); optional for a submitter withdrawing their own project. Raises
    `InvalidState` if the project is already `completed` or `withdrawn`.

    Marks any revision of `project` still `pending` (its current revision, if submitted and awaiting a
    decision) as `superseded`: once withdrawn, there's nothing left to approve or reject, and a stray
    `record_review`/`admin_decide` call (a queued Slack action, a reviewer who had the page open) must
    not be able to bring the project back to `approved`.
    """
    is_self = actor.user.id == project.submitter_id
    if not is_self and not actor.is_admin:
        raise NotAllowed("Only the project's lead or an admin may withdraw this project.")
    if project.admin_test:
        raise InvalidState("This is an admin's project for test runs: it can't be withdrawn.")

    _lock_project(session, project)
    if project.status in _TERMINAL_STATUSES:
        raise InvalidState(f"Cannot withdraw a project that is already {project.status.value!r}.")
    if not is_self and not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required for an admin withdrawal."})
    private_keys.refuse({"reason": reason})

    remaining = budget.remaining_cents(session, project)
    if remaining > 0:
        budget.add_entry(
            session,
            project=project,
            kind=BudgetEntryKind.RECLAIM,
            amount_cents=-remaining,
            actor=actor,
            reason=reason or "Reclaimed on withdrawal.",
        )

    project.status = ProjectStatus.WITHDRAWN
    project.finished_at = datetime.now(UTC)
    compute_watch.schedule_file_deletion(session, project, finished_at=project.finished_at)
    grants.cancel_pending(session, project, actor=actor, reason=reason or "The project was withdrawn.")
    _supersede_pending_revisions(session, project)

    if not is_self:
        audit.record(
            session,
            actor,
            "admin_withdraw",
            project=project,
            payload={"reclaimed_cents": max(remaining, 0)},
            reason=reason,
        )

    session.flush()
    quilt_events.sync_project(session, project)
    stash_archives.cancel_pending(session, project)
    stash_follows.sync(session, project)  # stops the follow
    return project


# --------------------------------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------------------------------


def get_project(session: Session, *, project_id: uuid.UUID) -> Project:
    """Fetch a project by id, or raise `NotFound`.

    This is a plain lookup: it doesn't itself decide who may *see* the result (SPEC.md doesn't define a
    single per-project view-visibility rule beyond the public gallery of `completed` projects) -- that's
    left to the caller/router.
    """
    project = session.get(Project, project_id)
    if project is None:
        raise NotFound(f"No project with id {project_id}.")
    return project


def list_projects_for_user(session: Session, *, user_id: uuid.UUID, admin_tests: bool = False) -> list[Project]:
    """Every project `user_id` leads or has joined the team of, newest first. Pending invitations are listed
    separately (`teams.pending_invitations`). An admin's test project (`krater.services.admin_tests`) is left out
    unless `admin_tests`: the CLI finds a test box's project in this list."""
    joined = sa.exists().where(
        ProjectMember.project_id == Project.id,
        ProjectMember.user_id == user_id,
        ProjectMember.accepted_at.is_not(None),
    )
    stmt = sa.select(Project).where(sa.or_(Project.submitter_id == user_id, joined)).order_by(Project.created_at.desc())
    if not admin_tests:
        stmt = stmt.where(Project.admin_test.is_(False))
    return list(session.scalars(stmt).all())


def review_queue(session: Session, actor: Actor) -> list[ProjectRevision]:
    """The submitted, still-`pending` current revisions `actor` may review right now.

    Reviewers only. Excludes projects `actor` leads, is on the team of or is invited to, and revisions `actor`
    has already reviewed (they couldn't record another decision on it anyway).
    """
    if not actor.is_reviewer:
        raise NotAllowed("Only reviewers have a review queue.")

    already_reviewed = sa.exists().where(Review.revision_id == ProjectRevision.id, Review.reviewer_id == actor.user.id)
    # Belt-and-suspenders alongside `withdraw` superseding its pending revision: a revision only
    # belongs in the queue while its *project* is actually in the status that stage is reviewed under
    # (see `_expected_project_status`) -- e.g. never a withdrawn or completed project's leftover
    # `pending` revision, whatever superseded it or didn't.
    stmt = (
        sa.select(ProjectRevision)
        .join(Project, Project.current_revision_id == ProjectRevision.id)
        .where(
            ProjectRevision.submitted_at.is_not(None),
            ProjectRevision.outcome == RevisionOutcome.PENDING,
            ~teams.conflict_clause(actor.user.id),
            ~already_reviewed,
            sa.or_(
                sa.and_(ProjectRevision.kind == RevisionKind.PROPOSAL, Project.status == ProjectStatus.PENDING_REVIEW),
                sa.and_(ProjectRevision.kind == RevisionKind.AMENDMENT, Project.status == ProjectStatus.APPROVED),
                sa.and_(
                    ProjectRevision.kind == RevisionKind.COMPLETION,
                    Project.status == ProjectStatus.PENDING_COMPLETION_REVIEW,
                ),
            ),
        )
        .order_by(ProjectRevision.submitted_at)
    )
    return list(session.scalars(stmt).all())


@dataclass(frozen=True)
class ProjectSummary:
    """A read model for a project's page: status, revisions, budget, and review-policy explanation."""

    project: Project
    status: ProjectStatus
    current_revision: ProjectRevision | None
    ceiling_cents: int
    spend_cents: int
    remaining_cents: int
    #: `None` unless the current revision is submitted and still awaiting a review decision.
    policy_explanation: str | None


def project_summaries(session: Session, projects: list[Project]) -> list[ProjectSummary]:
    """`project_summary` for a list of projects, without `policy_explanation`: the same few queries for any number."""
    ids = [project.id for project in projects]
    if not ids:
        return []
    # Fills in what each project's title, status and lead would otherwise load one by one.
    session.scalars(
        sa.select(Project)
        .where(Project.id.in_(ids))
        .options(
            selectinload(Project.submitter),
            selectinload(Project.current_revision),
            selectinload(Project.approved_revision),
        )
    ).all()
    money = budget.ceilings_and_spends(session, ids)
    return [
        ProjectSummary(
            project=project,
            status=project.status,
            current_revision=project.current_revision,
            ceiling_cents=money[project.id][0],
            spend_cents=money[project.id][1],
            remaining_cents=money[project.id][0] - money[project.id][1],
            policy_explanation=None,
        )
        for project in projects
    ]


def project_summary(session: Session, *, project: Project) -> ProjectSummary:
    """Build a `ProjectSummary` for `project`, for display in the UI."""
    current = project.current_revision
    ceiling = budget.ceiling_cents(session, project)
    spend = budget.latest_spend_cents(session, project)

    policy_explanation = None
    if current is not None and current.submitted_at is not None and current.outcome is RevisionOutcome.PENDING:
        policy_explanation = approval_policy.explain(session, current)

    return ProjectSummary(
        project=project,
        status=project.status,
        current_revision=current,
        ceiling_cents=ceiling,
        spend_cents=spend,
        remaining_cents=ceiling - spend,
        policy_explanation=policy_explanation,
    )
