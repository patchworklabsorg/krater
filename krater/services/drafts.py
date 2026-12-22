"""The proposals and amendments a team has written but not submitted, and what would stop a submit of each now
(docs/SPEC.md "Unsubmitted drafts", issue #127).

Many proposals stay drafts because of something their team doesn't see: a missing answer, no full Slack membership,
no demographics answers, a repository Krater can't read. `overview` lists them all for admins.

- **Which drafts.** The ones `projects.submit` would take now (`projects.waiting_application`). A completion write-up
  isn't one: its project is running, and its submit has other checks.
- **The checks** are the submit's own, through `krater.services.submit_checks`, made for each team member: Slack and
  demographics are the submitter's, so one member who passes both can submit for the team.
- **It only reads.** Names and the members' answers come from Weave each time and are never stored.
- **What it asks.** Weave, through the directory's short cache, once per member. A lookup that fails leaves only that
  member "not checked"; after `WEAVE_FAILURES` in a row Weave counts as down and isn't asked again. A page holds
  `PAGE_SIZE` drafts and asks about at most `WEAVE_LOOKUPS` members, since a team has no size limit. It never asks
  Slack or Stash: Slack membership is Weave's answer or "not checked", and the repository is the last answer kept
  (`repo_access.last_known`) or "not checked".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session, selectinload

from krater.config import get_settings
from krater.models import Project, ProjectRevision, ProjectStatus, User
from krater.services import repo_access, submit_checks, users
from krater.services.actor import Actor
from krater.services.errors import NotAllowed
from krater.services.guardian import teams_users
from krater.services.projects import waiting_application
from krater.slack import SlackClient
from krater.weave import WeaveClient, WeaveUnavailableError, WeaveUser

#: The checklist items that are a member's own; the others are the draft's.
MEMBER_ITEMS = ("slack", "demographics")

#: Failed directory lookups in a row after which Weave counts as down: one member it can't answer about doesn't hide the
#: others, and a down Weave costs a few timeouts, not one per member.
WEAVE_FAILURES = 3
#: Drafts on one page of the admin list.
PAGE_SIZE = 25
#: The most directory lookups one page makes. The members past them show as "not checked".
WEAVE_LOOKUPS = 100

BLOCKED = "blocked"
READY = "ready"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class MemberState:
    """What a submit by one team member would meet. `checklist` is `None` when Weave didn't answer, or doesn't list
    them as active (`gone`)."""

    user: User
    name: str
    checklist: submit_checks.Checklist | None = None
    gone: bool = False

    @property
    def items(self) -> list[submit_checks.Item]:
        """Their own checks that aren't done: to do, or not known."""
        if self.checklist is None:
            return []
        return [item for key in MEMBER_ITEMS if (item := self.checklist.item(key)) is not None and not item.done]

    @property
    def state(self) -> str:
        if self.gone or any(item.state == submit_checks.TODO for item in self.items):
            return BLOCKED
        return UNKNOWN if self.checklist is None or self.items else READY


@dataclass(frozen=True)
class WaitingDraft:
    project: Project
    draft: ProjectRevision
    edited_at: datetime
    answers: submit_checks.Item
    #: `None` when the project has no GitHub link to check.
    repository: submit_checks.Item | None
    repository_checked_at: datetime | None
    members: list[MemberState]

    @property
    def edit_recorded(self) -> bool:
        """Whether `edited_at` is a recorded save, not the estimate for a draft from before Krater kept it."""
        return self.draft.edited_at is not None

    @property
    def state(self) -> str:
        """`BLOCKED` when nobody on the team could submit it now, `READY` when somebody could, as far as Krater knows,
        and `UNKNOWN` when Weave or Slack would have to say."""
        if any(item is not None and item.state == submit_checks.TODO for item in (self.answers, self.repository)):
            return BLOCKED
        states = {member.state for member in self.members}
        if READY in states:
            return READY
        return UNKNOWN if UNKNOWN in states else BLOCKED


@dataclass(frozen=True)
class Overview:
    """One page of the list."""

    rows: list[WaitingDraft]
    total: int
    page: int
    pages: int
    #: Weave didn't answer about somebody on this page.
    weave_failed: bool = False
    #: The page has more members than it asks Weave about.
    capped: bool = False


def last_edited(project: Project, draft: ProjectRevision) -> datetime:
    """When the team last saved `draft`. For one it hasn't saved since Krater began to record it: when it was opened,
    or when anything on the project itself last changed, if later."""
    return draft.edited_at or max(draft.created_at, project.updated_at)


def waiting(session: Session) -> list[tuple[Project, ProjectRevision]]:
    """Every project with a draft to submit, and that draft; the one left alone longest comes first."""
    stmt = (
        sa.select(Project)
        .join(ProjectRevision, Project.current_revision_id == ProjectRevision.id)
        .where(
            ProjectRevision.submitted_at.is_(None),
            Project.status.in_((ProjectStatus.DRAFT, ProjectStatus.CHANGES_REQUESTED, ProjectStatus.APPROVED)),
        )
        # Not `joinedload`: Postgres refuses to lock a row of an outer join, and a caller may lock the project later.
        .options(selectinload(Project.current_revision), selectinload(Project.members))
    )
    found = [(project, draft) for project in session.scalars(stmt) if (draft := waiting_application(project))]
    return sorted(found, key=lambda pair: (last_edited(*pair), pair[0].id))


def member_checklist(
    session: Session,
    slack_client: SlackClient | None,
    record: WeaveUser,
    user: User,
    project: Project,
    draft: ProjectRevision,
    *,
    repository: repo_access.AccessAnswer | None = None,
) -> submit_checks.Checklist:
    """What a submit of `draft` by `user` would check, from their directory `record`."""
    return submit_checks.checklist(
        session,
        slack_client,
        users.actor_from_record(user, record),
        project,
        draft,
        return_to=f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/edit",
        repository=repository,
        slack_id=record.slack_id,
    )


def overview(session: Session, actor: Actor, weave_client: WeaveClient, *, page: int = 1) -> Overview:
    """One page of the waiting drafts with their blockers, longest untouched first. Admins only. A page outside the
    list gives the nearest one."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may see every team's drafts.")
    records: dict[str, WeaveUser | None] = {}
    failed: set[str] = set()
    in_a_row = 0
    capped = False
    rows = []
    found = waiting(session)
    pages = max(1, -(-len(found) // PAGE_SIZE))
    page = min(max(page, 1), pages)
    shown = found[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    team = teams_users(session, [project for project, _ in shown])
    for project, draft in shown:
        known = repo_access.last_known(project, draft)
        members = []
        for user in team[project.id]:
            sub = user.weave_sub
            if sub not in records and sub not in failed and in_a_row < WEAVE_FAILURES:
                if len(records) + len(failed) >= WEAVE_LOOKUPS:
                    capped = True
                else:
                    try:
                        records[sub] = weave_client.get_user(sub)
                        in_a_row = 0
                    except WeaveUnavailableError:
                        failed.add(sub)
                        in_a_row += 1
            if sub not in records:
                members.append(MemberState(user, sub))
                continue
            record = records[sub]
            if record is None or not record.active:
                members.append(MemberState(user, (record.name if record else "") or sub, gone=True))
                continue
            checklist = member_checklist(session, None, record, user, project, draft, repository=known)
            members.append(MemberState(user, record.name or sub, checklist))
        rows.append(
            WaitingDraft(
                project=project,
                draft=draft,
                edited_at=last_edited(project, draft),
                answers=submit_checks.answers_item(project, draft),
                repository=submit_checks.repository_item(project, known),
                repository_checked_at=known.at if known else None,
                members=members,
            )
        )
    return Overview(rows, len(found), page, pages, weave_failed=bool(failed), capped=capped)


__all__ = [
    "BLOCKED",
    "PAGE_SIZE",
    "READY",
    "UNKNOWN",
    "WEAVE_FAILURES",
    "WEAVE_LOOKUPS",
    "MemberState",
    "Overview",
    "WaitingDraft",
    "last_edited",
    "member_checklist",
    "overview",
    "waiting",
]
