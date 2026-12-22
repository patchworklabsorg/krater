"""The weekly Slack message to a team whose draft waits, with what would stop a submit now (docs/SPEC.md "Draft
reminders", issue #126).

Off until an admin turns it on at `/admin/drafts`, which shows the text (`site_settings`). The worker runs `run` a few
times on each weekday; the drafts and their checks are `krater.services.drafts`, the same as the admin list.

- **Who.** Each team member with a Slack account, about a draft nobody saved for `draft_reminder_idle_days` days.
- **How often.** At most one reminder per project in `WEEK`, and at most `draft_reminder_max` per draft, whatever the
  team saves in between.
- **Never twice.** The reminder is committed before its first message goes out. A crash between the two loses that
  reminder (or the rest of its messages) and never repeats one. A message Slack refuses, or may have taken before the
  connection broke, isn't tried again either: the next reminder comes a week later.
- **It stops** when the draft is submitted or the project withdrawn: that is checked again, with the project locked,
  as the reminder is recorded.
- **Weave down** stops the run before anything is recorded, so those drafts are due again at the next one.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import DraftReminder, Project, ProjectRevision, RevisionKind, SiteSettings
from krater.services import drafts, repo_access, site_settings, submit_checks
from krater.services.guardian import team_users
from krater.services.projects import waiting_application
from krater.services.slack_notify import _escape_mrkdwn
from krater.slack import SlackClient, SlackRequestFailedError, SlackUnavailableError
from krater.weave import WeaveClient, WeaveUnavailableError

logger = logging.getLogger(__name__)

#: The least time between two reminders about one project.
WEEK = timedelta(days=7)
#: Projects reminded in one run. Each may cost one of Stash's 20 repository checks a minute, which submits need too.
PROJECTS_PER_RUN = 10


@dataclass
class Result:
    reminded: int = 0
    messages: int = 0
    #: What went wrong, for the admin alert. Names no member or project.
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Sent:
    """The reminders about one draft so far."""

    count: int
    last_at: datetime
    #: The messages Slack took, over all of them.
    delivered: int


def sent_by_draft(session: Session) -> dict[uuid.UUID, Sent]:
    """Each draft's reminders, by revision id."""
    rows = session.execute(
        sa.select(
            DraftReminder.revision_id,
            sa.func.count(),
            sa.func.max(DraftReminder.created_at),
            sa.func.sum(DraftReminder.delivered),
        ).group_by(DraftReminder.revision_id)
    )
    return {revision_id: Sent(count, last_at, delivered) for revision_id, count, last_at, delivered in rows}


def _next_number(
    session: Session, settings: SiteSettings, project: Project, draft: ProjectRevision, *, now: datetime
) -> int | None:
    """The number of the reminder `draft` is due now, or `None`."""
    if drafts.last_edited(project, draft) > now - timedelta(days=settings.draft_reminder_idle_days):
        return None
    last = session.scalar(
        sa.select(sa.func.max(DraftReminder.created_at)).where(DraftReminder.project_id == project.id)
    )
    if last is not None and last > now - WEEK:
        return None
    sent = session.scalar(
        sa.select(sa.func.count()).select_from(DraftReminder).where(DraftReminder.revision_id == draft.id)
    )
    return sent + 1 if sent < settings.draft_reminder_max else None


def due(session: Session, *, now: datetime) -> list[tuple[Project, ProjectRevision]]:
    """The drafts that would get a reminder now, whether or not reminders are on; longest untouched first."""
    settings = site_settings.current(session)
    return [
        (project, draft)
        for project, draft in drafts.waiting(session)
        if _next_number(session, settings, project, draft, now=now) is not None
    ]


def run(
    session: Session,
    weave_client: WeaveClient,
    slack_client: SlackClient,
    repository: Callable[[str], repo_access.AccessAnswer],
    *,
    now: datetime,
    limit: int = PROJECTS_PER_RUN,
) -> Result:
    """Send the reminders that are due, for at most `limit` projects. `repository` asks Stash about a link (it fails
    open). Commits each reminder before its messages, and the count after each. Does nothing while they're off."""
    result = Result()
    if not site_settings.current(session).draft_reminders_enabled:
        return result
    for project, draft in due(session, now=now):
        if result.reminded >= limit:
            break
        try:
            checked = _checklists(session, weave_client, slack_client, repository, project, draft)
        except WeaveUnavailableError:
            result.problems.append("Weave couldn't be reached, so the rest of the draft reminders wait")
            break
        if not checked.members:
            continue  # nobody on the team has Slack
        reminder = _record(session, project, draft, checked, now=now)
        if reminder is None:
            session.rollback()  # it was submitted, withdrawn or saved while Krater checked: free the lock
            continue
        maximum = site_settings.current(session).draft_reminder_max
        session.commit()
        result.reminded += 1
        for slack_id, checklist in checked.members:
            blocks, text = message(
                project_id=project.id,
                title=project.title,
                kind=draft.kind,
                blockers=checklist.blockers,
                number=reminder.number,
                maximum=maximum,
            )
            try:
                slack_client.post_message(slack_id, blocks=blocks, text=text)
            except SlackRequestFailedError as exc:
                # This member's account; the others still get theirs.
                logger.warning("krater.draft_reminders: Slack refused a message about project %s (%s)", project.id, exc)
                continue
            except SlackUnavailableError:
                logger.exception("krater.draft_reminders: Slack couldn't be reached for project %s", project.id)
                result.problems.append("Slack couldn't be reached, so the rest of the draft reminders wait")
                return result
            result.messages += 1
            reminder.delivered += 1
            session.commit()
    return result


@dataclass(frozen=True)
class _Checked:
    #: Each member to message: their Slack id, and what a submit by them would check.
    members: list[tuple[str, submit_checks.Checklist]]
    url: str | None
    answer: repo_access.AccessAnswer | None


def _checklists(
    session: Session,
    weave_client: WeaveClient,
    slack_client: SlackClient,
    repository: Callable[[str], repo_access.AccessAnswer],
    project: Project,
    draft: ProjectRevision,
) -> _Checked:
    """Ask Weave, Slack and Stash what each member would need. Before the lock: these can be slow."""
    people = []
    for user in team_users(session, project):
        record = weave_client.get_user(user.weave_sub, fresh=True)
        if record is None or not record.active:
            continue
        slack_id = record.slack_id or user.slack_user_id
        if slack_id:
            people.append((slack_id, user, record))
    url = repo_access.url_to_check(project) if people else None
    answer = repository(url) if url is not None else None
    members = [
        (
            slack_id,
            drafts.member_checklist(session, slack_client, record, user, project, draft, repository=answer),
        )
        for slack_id, user, record in people
    ]
    return _Checked(members, url, answer)


def _record(
    session: Session, project: Project, draft: ProjectRevision, checked: _Checked, *, now: datetime
) -> DraftReminder | None:
    """Lock the project, check that the reminder is still due, and record it; `None` when it isn't. The caller
    commits. A submit or withdrawal takes the same lock, so it either stops this reminder or comes after it."""
    session.refresh(project, with_for_update=True)
    session.refresh(draft)
    if waiting_application(project) is not draft:
        return None
    settings = site_settings.current(session)
    session.refresh(settings)
    number = _next_number(session, settings, project, draft, now=now)
    if number is None or not settings.draft_reminders_enabled:
        return None
    if checked.url is not None and checked.answer is not None:
        repo_access.remember(draft, checked.url, checked.answer, now=now)  # for the admin list
    reminder = DraftReminder(project_id=project.id, revision_id=draft.id, number=number, delivered=0, created_at=now)
    session.add(reminder)
    session.flush()
    return reminder


def message(
    *,
    project_id: uuid.UUID,
    title: str,
    kind: RevisionKind,
    blockers: Sequence[submit_checks.Item],
    number: int,
    maximum: int,
) -> tuple[list[dict], str]:
    """The direct message to one member: `blockers` are what they would need before they can submit."""
    base = get_settings().base_url.rstrip("/")
    edit = f"{base}/projects/{project_id}/edit?check=1"
    name = f"*<{edit}|{_escape_mrkdwn(title) or 'Untitled proposal'}>*"
    what = f"Your amendment to {name}" if kind is RevisionKind.AMENDMENT else f"Your proposal {name}"
    parts = [
        f"{what} is saved in Krater as a draft. Saving doesn't send it: reviewers see it once you submit it.",
        submit_checks.not_final(kind),
    ]
    if blockers:
        parts.append("*Before you can submit it:*\n" + "\n".join(f"• {_line(item, base)}" for item in blockers))
    else:
        parts.append(
            "Krater knows of nothing that stops you. When you're ready, tick the Submission Criteria box at the "
            "bottom of the form and choose *Save and submit for review*."
        )
    parts.append(
        "Still working on it? Take the time you need. "
        + (
            "This is the last reminder about this draft."
            if number >= maximum
            else f"This is reminder {number} of at most {maximum}, and they stop when you submit."
        )
    )
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": part}} for part in parts]
    return blocks, "\n\n".join(parts)


def preview(maximum: int) -> list[str]:
    """The message as an admin reads it before turning reminders on: an example draft with two things to do, in plain
    text (no Slack markup)."""
    items = [
        submit_checks.Item(
            "answers", submit_checks.TODO, "2 answers missing or too long", "Fill them in and save the draft."
        ),
        submit_checks.Item(
            "repository",
            submit_checks.TODO,
            "Krater can't read your repository",
            repo_access.needs_access_message("pwlbot"),
        ),
    ]
    blocks, _ = message(
        project_id=uuid.UUID(int=0),
        title="Example project",
        kind=RevisionKind.PROPOSAL,
        blockers=items,
        number=1,
        maximum=maximum,
    )
    return [re.sub(r"<[^|>]+\|([^>]+)>", r"\1", block["text"]["text"]).replace("*", "") for block in blocks]


def _line(item: submit_checks.Item, base: str) -> str:
    # The repository's detail says its title again, with what to do.
    words = [item.detail] if item.key == "repository" else [f"{item.title}.", item.detail]
    line = " ".join(_escape_mrkdwn(each) for each in words if each)
    if item.link:
        link = f"{base}{item.link}" if item.link.startswith("/") else item.link
        line += f" <{link}|{_escape_mrkdwn(item.link_text)}>"
    return line


__all__ = ["PROJECTS_PER_RUN", "WEEK", "Result", "Sent", "due", "message", "preview", "run", "sent_by_draft"]
