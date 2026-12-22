"""The weekly Slack message to a team whose draft waits, with what would stop a submit now (docs/SPEC.md "Draft
reminders", issue #126).

Off until an admin turns it on at `/admin/drafts`, which shows the text (`site_settings`). The worker runs `run` a few
times on each weekday; the drafts and their checks are `krater.services.drafts`, the same as the admin list.

- **Who.** Each team member whose directory record has a Slack account, about a draft nobody saved for
  `draft_reminder_idle_days` days. The message holds what that person still has to do, so it goes only to the account
  Weave gives now, never to the one Krater stored, which may be someone else's since.
- **How often.** At most one reminder per project in `WEEK`, and at most `draft_reminder_max` per draft, whatever the
  team saves in between.
- **Never twice.** The reminder is committed before its first message goes out, and each message is one request that is
  never sent again. A crash between the two loses that reminder (or the rest of its messages) and never repeats one. A
  message Slack may have taken before the connection broke isn't tried again either: the next reminder comes a week
  later. Only when an error that stops the run (below) meets a team before anyone got a message, and Slack clearly
  refused it, is the reminder taken back, so it is due again.
- **It stops** when the draft is submitted or the project withdrawn, and for a person who leaves the team: that is
  checked again, with the project locked, as the reminder is recorded, and once more before each message.
- **Slack trouble.** An error about one member's account (`MEMBER_ERRORS`) skips that member; a team where Slack refuses
  everyone has still used up its reminder, so it isn't tried again at every run. An error every message would meet
  (`APP_ERRORS`), or an unclear one, stops the run and is reported. Any other error is reported and ends that team's
  reminder, and the run stops when a second team meets the same one.
- **Weave trouble** skips that team before anything is recorded, so it is due again at the next run. After
  `drafts.WEAVE_FAILURES` failed lookups in a row the run stops.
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
from krater.services import drafts, repo_access, site_settings, submit_checks, teams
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
#: Slack's errors about the one account a message was for.
MEMBER_ERRORS = frozenset({"cannot_dm_bot", "channel_not_found", "user_disabled", "user_not_found", "user_not_visible"})
#: Slack's errors about Krater's app or token, which every other message would meet too.
APP_ERRORS = frozenset(
    {
        "access_denied",
        "account_inactive",
        "accesslimited",
        "ekm_access_denied",
        "enterprise_is_restricted",
        "invalid_auth",
        "messages_tab_disabled",
        "missing_scope",
        "no_permission",
        "not_allowed_token_type",
        "not_authed",
        "org_login_required",
        "rate_limited",
        "ratelimited",
        "team_access_not_granted",
        "token_expired",
        "token_revoked",
    }
)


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


def _last_by_project(session: Session) -> dict[uuid.UUID, datetime]:
    """When each project got its last reminder, about any of its drafts."""
    stmt = sa.select(DraftReminder.project_id, sa.func.max(DraftReminder.created_at)).group_by(DraftReminder.project_id)
    return {project_id: last_at for project_id, last_at in session.execute(stmt)}


def _next_number(
    settings: SiteSettings,
    project: Project,
    draft: ProjectRevision,
    *,
    last_at: datetime | None,
    sent: Sent | None,
    now: datetime,
) -> int | None:
    """The number of the reminder `draft` is due now, or `None`. `last_at` is the project's last one, `sent` are this
    draft's."""
    if drafts.last_edited(project, draft) > now - timedelta(days=settings.draft_reminder_idle_days):
        return None
    if last_at is not None and last_at > now - WEEK:
        return None
    count = sent.count if sent else 0
    return count + 1 if count < settings.draft_reminder_max else None


def due(session: Session, *, now: datetime) -> list[tuple[Project, ProjectRevision]]:
    """The drafts that would get a reminder now, whether or not reminders are on; longest untouched first."""
    settings = site_settings.current(session)
    last, sent = _last_by_project(session), sent_by_draft(session)
    return [
        (project, draft)
        for project, draft in drafts.waiting(session)
        if _next_number(settings, project, draft, last_at=last.get(project.id), sent=sent.get(draft.id), now=now)
        is not None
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
    skipped = 0
    lookups = _Lookups()
    unknown: set[str] = set()
    for project, draft in due(session, now=now):
        if result.reminded >= limit:
            break
        try:
            checked = _checklists(session, weave_client, slack_client, repository, project, draft, lookups)
        except WeaveUnavailableError:
            skipped += 1
            if lookups.in_a_row >= drafts.WEAVE_FAILURES:
                result.problems.append("Weave couldn't be reached, so the rest of the draft reminders wait")
                break
            continue
        if checked is None:
            skipped += 1  # somebody on it is in `lookups.failed`: asking again would only look like a down Weave
            continue
        if not checked.members:
            continue  # nobody on the team has Slack
        reminder = _record(session, project, draft, checked, now=now)
        if reminder is None:
            session.rollback()  # it was submitted, withdrawn or saved while Krater checked: free the lock
            continue
        maximum = site_settings.current(session).draft_reminder_max
        session.commit()
        outcome = _send(session, slack_client, project, draft, checked, reminder, maximum)
        result.messages += reminder.delivered
        if outcome.stop and not outcome.unclear and not reminder.delivered:
            session.delete(reminder)  # nobody can have got it, so it's due again
            session.commit()
        else:
            result.reminded += 1
        if outcome.problem:
            result.problems.append(outcome.problem)
        if outcome.stop or outcome.unknown in unknown:
            break
        if outcome.unknown:
            unknown.add(outcome.unknown)
    if skipped:
        result.problems.append(f"Weave didn't answer about a member of {skipped} team(s), so their reminders wait")
    return result


@dataclass(frozen=True)
class _Outcome:
    #: What went wrong, for the admin alert.
    problem: str = ""
    #: Every other message would meet it too.
    stop: bool = False
    #: A message may or may not have arrived.
    unclear: bool = False
    #: The error Slack refused with, when Krater doesn't know whether it's about the member or the app.
    unknown: str | None = None


def _send(
    session: Session,
    slack_client: SlackClient,
    project: Project,
    draft: ProjectRevision,
    checked: _Checked,
    reminder: DraftReminder,
    maximum: int,
) -> _Outcome:
    """Message each member once, counting on `reminder` the messages Slack took."""
    for user_id, slack_id, checklist in checked.members:
        waits = _still_waits(session, project, draft) and teams.on_team(project, user_id)
        session.commit()  # hold no transaction open while Slack answers
        if not waits:
            continue
        blocks, text = message(
            project_id=project.id,
            title=project.title,
            kind=draft.kind,
            blockers=checklist.blockers,
            number=reminder.number,
            maximum=maximum,
        )
        try:
            slack_client.post_message_once(slack_id, blocks=blocks, text=text)
        except SlackRequestFailedError as exc:
            logger.warning("krater.draft_reminders: Slack refused a message about project %s (%s)", project.id, exc)
            if exc.refused and exc.code in MEMBER_ERRORS:
                continue  # this member's account; the others still get theirs
            problem = f"Slack refused a message ({exc.code or 'no reason given'})"
            if exc.refused and exc.code and exc.code not in APP_ERRORS:
                return _Outcome(problem, unknown=exc.code)
            return _Outcome(f"{problem}, so the rest of the reminders wait", stop=True, unclear=not exc.refused)
        except SlackUnavailableError:
            logger.exception("krater.draft_reminders: Slack couldn't be reached for project %s", project.id)
            return _Outcome(
                "Slack couldn't be reached, so the rest of the draft reminders wait", stop=True, unclear=True
            )
        reminder.delivered += 1
        session.commit()
    return _Outcome()


def _still_waits(session: Session, project: Project, draft: ProjectRevision) -> bool:
    """Read the project, its team and the draft again: whether the team could still submit it."""
    session.refresh(project)
    session.refresh(project, ["current_revision", "members"])
    session.refresh(draft)
    return waiting_application(project) is draft


@dataclass(frozen=True)
class _Checked:
    #: Each member to message: who, their Slack id, and what a submit by them would check.
    members: list[tuple[uuid.UUID, str, submit_checks.Checklist]]
    url: str | None
    answer: repo_access.AccessAnswer | None


@dataclass
class _Lookups:
    """How this run's directory lookups went."""

    #: The members Weave couldn't answer about.
    failed: set[str] = field(default_factory=set)
    #: Failures since the last lookup that worked.
    in_a_row: int = 0


def _checklists(
    session: Session,
    weave_client: WeaveClient,
    slack_client: SlackClient,
    repository: Callable[[str], repo_access.AccessAnswer],
    project: Project,
    draft: ProjectRevision,
    lookups: _Lookups,
) -> _Checked | None:
    """Ask Weave, Slack and Stash what each member would need. Before the lock: these can be slow. `None` when Weave
    already failed to answer about a member in this run (`lookups`, which this keeps up to date)."""
    team = team_users(session, project)
    if any(user.weave_sub in lookups.failed for user in team):
        return None
    people = []
    for user in team:
        try:
            record = weave_client.get_user(user.weave_sub, fresh=True)
        except WeaveUnavailableError:
            lookups.failed.add(user.weave_sub)
            lookups.in_a_row += 1
            raise
        lookups.in_a_row = 0
        if record is not None and record.active and record.slack_id:
            people.append((user, record))
    url = repo_access.url_to_check(project) if people else None
    answer = repository(url) if url is not None else None
    members = [
        (
            user.id,
            record.slack_id,
            drafts.member_checklist(session, slack_client, record, user, project, draft, repository=answer),
        )
        for user, record in people
    ]
    return _Checked(members, url, answer)


def _record(
    session: Session, project: Project, draft: ProjectRevision, checked: _Checked, *, now: datetime
) -> DraftReminder | None:
    """Lock the project, check that the reminder is still due, and record it; `None` when it isn't. The caller
    commits. A submit or withdrawal takes the same lock, so it either stops this reminder or comes after it."""
    session.refresh(project, with_for_update=True)
    if not _still_waits(session, project, draft):
        return None
    if not any(teams.on_team(project, user_id) for user_id, _, _ in checked.members):
        return None  # everyone Krater would message has left the team
    settings = site_settings.current(session)
    session.refresh(settings)
    last_at, sent = _last_by_project(session).get(project.id), sent_by_draft(session).get(draft.id)
    number = _next_number(settings, project, draft, last_at=last_at, sent=sent, now=now)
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


__all__ = [
    "APP_ERRORS",
    "MEMBER_ERRORS",
    "PROJECTS_PER_RUN",
    "WEEK",
    "Result",
    "Sent",
    "due",
    "message",
    "preview",
    "run",
    "sent_by_draft",
]
