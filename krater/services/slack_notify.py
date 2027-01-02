"""Slack channel/message upkeep: creating and populating a project's private review channel, updating
the review message once a decision is made, posting admin overrides, archiving finished channels, and
the periodic reconcile pass that catches anything a web request's deferred job missed.

Framework-free (no FastAPI, no procrastinate) so it can be unit-tested directly against
`krater.slack.FakeSlackClient`/`krater.weave.StubWeaveClient` and driven by the worker's task wrappers
(`krater/worker/app.py`) alike. Every function here is safe
to call repeatedly: each one re-checks the state it would otherwise duplicate (an already-created
channel, an already-posted message, an already-archived channel, an already-posted budget notification)
before doing anything, so a retried or re-run job never double-posts.

See `docs/SPEC.md` "Slack integration" for the design this implements.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute.clusters import AUDIT_BACK as AUDIT_CLUSTER_BACK
from krater.compute.clusters import AUDIT_LOST as AUDIT_CLUSTER_LOST
from krater.compute.runner_api import AUDIT_BOX_SAVE_FAILING
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    FundingHold,
    PastProject,
    PastProjectInvite,
    Project,
    ProjectRevision,
    ProjectStatus,
    ProjectUpdate,
    ReviewDecision,
    RevisionKind,
    RevisionOutcome,
    SlackDirectMessage,
    SlackNotification,
    User,
)
from krater.services import (
    boxes,
    compute_settings,
    compute_watch,
    funding_holds,
    grants,
    job_notices,
    ospool_grants,
    provider_settings,
    result_archive,
    teams,
)
from krater.services.actor import GROUP_REVIEWER
from krater.services.budget import format_cents
from krater.services.budget_alerts import AUDIT_BUDGET_TEARDOWN, AUDIT_BUDGET_WARNING
from krater.services.compute_jobs import (
    AUDIT_BOX_DESTROY_SOON,
    AUDIT_BOX_DESTROYED,
    AUDIT_BOX_STOPPED,
    AUDIT_CHECKPOINT_OVERDUE,
    AUDIT_JOB_ENDED,
    AUDIT_JOB_IDLE,
    AUDIT_TRANSFER_WARNING,
)
from krater.services.grants import AUDIT_GRANT_HELD, AUDIT_GRANT_RELEASED
from krater.slack.client import SlackClient
from krater.slack.errors import SlackChannelMissingError, SlackError, SlackRequestFailedError, SlackUnavailableError
from krater.weave import links as weave_links
from krater.weave.client import WeaveClient
from krater.weave.errors import WeaveUnavailableError

logger = logging.getLogger(__name__)

#: Admins' test projects (`krater.services.admin_tests`) never get a channel, so their notices would wait for ever.
_ADMIN_TESTS = sa.select(Project.id).where(Project.admin_test.is_(True))

#: Slack channel names: lowercase letters, numbers and hyphens, 80 characters max.
_MAX_CHANNEL_NAME_LENGTH = 80
_MAX_WRITE_UP_EXCERPT_LENGTH = 400
#: How long a submission's own deferred job has to post its review message before the reconcile posts it. Without
#: the wait, a reconcile run that starts while that job is still running could post the message twice.
MISSED_REVIEW_MESSAGE_GRACE = timedelta(minutes=10)
#: The oldest submission the reconcile posts a missed review message for.
MISSED_REVIEW_MESSAGE_WINDOW = timedelta(days=7)
#: How long a finished (`completed`/`withdrawn`) project's channels stay open, for the last questions and thanks,
#: before the periodic reconcile archives them.
ARCHIVE_AFTER = timedelta(days=7)
#: Job-ended messages to the submitter go only for jobs that ended this recently: turning the setting on doesn't
#: message about old jobs, and a message Slack refuses is retried until then.
DIRECT_MESSAGE_WINDOW = timedelta(hours=2)
#: `dm_job_endings` values.
DM_NEVER, DM_FAILURES, DM_ALWAYS = 0, 1, 2


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "project"


def channel_name_for(project: Project) -> str:
    """The Slack channel name for `project`: `ganymede-<slug>-<short id>`, lowercase, within Slack's
    80-character limit. The short id keeps it unique even if two projects share a title/slug."""
    short_id = project.id.hex[:8]
    slug = _slugify(project.title)[: _MAX_CHANNEL_NAME_LENGTH - len("ganymede--") - len(short_id)]
    return f"ganymede-{slug}-{short_id}"


def review_channel_name_for(project: Project) -> str:
    """The reviewers-only channel's name: `ganymede-rev-<slug>-<short id>`, beside the team's `channel_name_for`."""
    short_id = project.id.hex[:8]
    slug = _slugify(project.title)[: _MAX_CHANNEL_NAME_LENGTH - len("ganymede-rev--") - len(short_id)]
    return f"ganymede-rev-{slug}-{short_id}"


def _escape_mrkdwn(text: str) -> str:
    """Escape the three characters Slack's mrkdwn parser treats specially, so a project title,
    write-up, reject reason or Weave display name containing `<!channel>`, `<!here>`, a user/channel
    mention (`<@U…>`/`<#C…>`), or a link-hijack (`<https://phish|Approve>`) renders as inert literal
    text in a block's `mrkdwn`-typed `text` field instead of being interpreted by Slack. Order matters:
    `&` must be escaped first, or escaping `<`/`>` afterwards would double-escape the `&` this
    introduces into `&lt;`/`&gt;`. Only for `mrkdwn` text -- a message's own top-level `text` fallback
    (used for notifications/previews) isn't parsed as mrkdwn, so it's left as-is."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _funding_hold_label(value: str | None) -> str | None:
    """A held grant's `funding_hold` payload value as the hold reads in a sentence ("awaiting funding"), or `None`
    when the grant waits on verification. An unknown value still reads as a hold, never as verification."""
    if not value:
        return None
    try:
        return funding_holds.LABELS[FundingHold(value)].lower()
    except ValueError:
        return "on a funding hold"


def _slack_ids(people: list[User]) -> set[str]:
    """The Slack ids of everyone in `people` who has one. Nobody is filtered by guest status here: the live client
    invites with `force` and skips anyone Slack refuses (see `LiveSlackClient.invite_users`), so one guest never
    blocks the rest."""
    return {person.slack_user_id for person in people if person.slack_user_id}


def _reviewer_slack_ids(session: Session, weave_client: WeaveClient) -> set[str]:
    """Slack ids for every active user Weave says holds `ganymede:reviewer`: Weave's `slack_id`, else the
    one stored on their Krater user row."""
    ids: set[str] = set()
    for reviewer in weave_client.list_users_with_role(GROUP_REVIEWER):
        if not reviewer.active:
            continue
        slack_id = reviewer.slack_id
        if not slack_id:
            user = session.scalars(sa.select(User).where(User.weave_sub == reviewer.sub)).first()
            if user is not None:
                slack_id = user.slack_user_id
        if slack_id:
            ids.add(slack_id)
    return ids


def _team_slack_ids(session: Session, weave_client: WeaveClient, *, project: Project) -> list[str]:
    """The project's team (its lead and accepted members) and every current Ganymede reviewer -- everyone
    `docs/SPEC.md` says should be in a project's channel -- resolved to Slack user ids."""
    people = list(session.scalars(sa.select(User).where(User.id.in_(teams.team_user_ids(project)))))
    ids = _slack_ids(people) | _reviewer_slack_ids(session, weave_client)
    return sorted(ids)


def _invite(slack_client: SlackClient, channel_id: str, people: set[str], *, keep_out: set[str] = frozenset()) -> None:
    """Invite `people` to `channel_id`, and the accounts that belong in every channel (`slack_extra_member_ids`) except
    those in `keep_out`. If Slack refuses that, it's asked again for `people` alone, so an extra account it won't take
    never holds up anyone else, or the review message that follows."""
    extras = set(get_settings().slack_extra_member_ids) - people - keep_out
    if extras:
        try:
            slack_client.invite_users(channel_id, sorted(people | extras))
            return
        except SlackChannelMissingError:
            raise
        except SlackRequestFailedError as exc:
            if exc.code == "ratelimited":  # not about the extras, and a second call at once would make it worse
                raise
            logger.warning("krater.slack invite with the extra members to %s: %s; trying without", channel_id, exc)
    if people:
        slack_client.invite_users(channel_id, sorted(people))


def ensure_channel(session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, project: Project) -> str:
    """Ensure `project` has a Slack channel, invite the current team and the extra members (`_invite`) to it, and return
    the channel id.

    Idempotent: creates the channel only if `project.slack_channel_id` is unset, or names a channel Slack no longer
    has for Krater (someone deleted it, or took Krater's app out of it). Always (re-)invites the
    current team -- cheap, and safe to re-run (`docs/SPEC.md`: "safe to retry: already_in_channel counts
    as success") -- so a team change (a new reviewer, a teammate who just joined) is picked up every call.
    """
    team_ids = set(_team_slack_ids(session, weave_client, project=project))
    if project.slack_channel_id is not None:
        try:
            _invite(slack_client, project.slack_channel_id, team_ids)
            return project.slack_channel_id
        except SlackChannelMissingError:
            logger.warning("krater.slack channel of project %s is gone from Slack; making a new one", project.id)
        for revision in project.revisions:
            revision.slack_team_message_ts = None  # it went with the channel: a decision posts anew
    project.slack_channel_id = slack_client.create_channel(channel_name_for(project))
    session.flush()
    _invite(slack_client, project.slack_channel_id, team_ids)
    return project.slack_channel_id


def remove_from_channel(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, project: Project, user_id: uuid.UUID
) -> bool:
    """Take someone who left `project`'s team, or was removed from it, out of its channel, which holds the project's
    review and budget talk. Not while they still belong there: back on the team, a current reviewer (reviewers are in
    every open channel), or an extra member (`slack_extra_member_ids`). Returns whether Slack was asked to remove
    them; safe to re-run."""
    if project.slack_channel_id is None or project.slack_channel_archived:
        return False
    if user_id in teams.team_user_ids(project):
        return False
    user = session.get(User, user_id)
    slack_id = user.slack_user_id if user is not None else None
    if not slack_id or slack_id in get_settings().slack_extra_member_ids:
        return False
    if slack_id in _reviewer_slack_ids(session, weave_client):
        return False
    slack_client.remove_user(project.slack_channel_id, slack_id)
    return True


def _conflict_slack_ids(session: Session, project: Project) -> set[str]:
    """Slack ids of the project's lead and everyone invited to its team, accepted or not: never in its reviewer
    channel, as they may never review it (`teams.conflict_user_ids`)."""
    people = list(session.scalars(sa.select(User).where(User.id.in_(teams.conflict_user_ids(project)))))
    return _slack_ids(people)


def _sync_review_channel_members(
    session: Session, slack_client: SlackClient, project: Project, reviewer_ids: set[str]
) -> None:
    """Invite every current reviewer and extra member (`_invite`) who isn't on `project`'s team to its reviewer channel,
    and take out any who has since joined, or been invited to, the team. Krater only ever invites those, so they're the
    only team members who could be in it (or one taken off `slack_extra_member_ids`, whom an admin removes by hand).

    A reviewer Slack won't take out fails the call, after the others are out, so no review is posted where they'd read
    it. An extra member it refuses to take out is only logged, as asking again won't help: an admin listed that account
    as one that may see reviews, and Slack may refuse one that was never in the channel."""
    conflicts = _conflict_slack_ids(session, project)
    _invite(slack_client, project.slack_review_channel_id, reviewer_ids - conflicts, keep_out=conflicts)
    failure: SlackRequestFailedError | None = None
    for slack_id in sorted((reviewer_ids | set(get_settings().slack_extra_member_ids)) & conflicts):
        try:
            slack_client.remove_user(project.slack_review_channel_id, slack_id)
        except SlackChannelMissingError:
            raise
        except SlackRequestFailedError as exc:
            if slack_id in reviewer_ids or not exc.refused or exc.code == "ratelimited":
                failure = failure or exc
            else:
                logger.error(
                    "krater.slack couldn't take extra member %s out of reviewer channel %s, though they're on the "
                    "project's team: %s",
                    slack_id,
                    project.slack_review_channel_id,
                    exc,
                )
    if failure is not None:
        raise failure


def ensure_review_channel(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, project: Project
) -> str:
    """Ensure `project` has its reviewers-only channel, with every current reviewer not on its team, and return its
    id. Idempotent: created only if `project.slack_review_channel_id` is unset, or names a channel that's gone.

    Only `notify_revision_submitted` calls this, when it posts a review message: a project's reviewer channel comes
    with its first submission after reviewer channels came in, never all at once for older projects."""
    reviewer_ids = _reviewer_slack_ids(session, weave_client)
    if project.slack_review_channel_id is not None:
        try:
            _sync_review_channel_members(session, slack_client, project, reviewer_ids)
            return project.slack_review_channel_id
        except SlackChannelMissingError:
            _forget_review_channel(session, project)
    project.slack_review_channel_id = slack_client.create_channel(review_channel_name_for(project))
    session.flush()
    _sync_review_channel_members(session, slack_client, project, reviewer_ids)
    return project.slack_review_channel_id


def _forget_review_channel(session: Session, project: Project) -> None:
    """Drop a reviewer channel Slack no longer has for Krater. A review still waiting for a decision loses its message
    too, so `sync_missed_review_messages` posts it again in a new channel; otherwise the next submission makes one."""
    logger.warning("krater.slack reviewer channel of project %s is gone from Slack; forgetting it", project.id)
    session.execute(
        sa.update(ProjectRevision)
        .where(
            ProjectRevision.project_id == project.id,
            ProjectRevision.outcome == RevisionOutcome.PENDING,
            ProjectRevision.slack_message_channel_id == project.slack_review_channel_id,
        )
        .values(slack_message_channel_id=None, slack_message_ts=None)
    )
    project.slack_review_channel_id = None
    session.flush()


def sync_review_channel(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, project: Project
) -> None:
    """Bring `project`'s open reviewer channel up to date after its team changed: a reviewer who joined the team leaves
    it. A no-op for a project without one (it's created with a review message, never here)."""
    if project.slack_review_channel_id is None or project.slack_review_channel_archived:
        return
    reviewer_ids = _reviewer_slack_ids(session, weave_client)
    _sync_review_channel_members(session, slack_client, project, reviewer_ids)


def _stage_label(revision: ProjectRevision) -> str:
    if revision.kind is RevisionKind.COMPLETION:
        return "Completion review"
    if revision.kind is RevisionKind.AMENDMENT:
        return "Top-up request" if revision.topup is not None else "Amendment review"
    return "Proposal review"


def _write_up_excerpt(write_up: str) -> str:
    write_up = write_up.strip()
    if len(write_up) <= _MAX_WRITE_UP_EXCERPT_LENGTH:
        return write_up
    return write_up[:_MAX_WRITE_UP_EXCERPT_LENGTH].rstrip() + "…"


def _budget_fields(revision: ProjectRevision) -> list[dict]:
    """The amounts on a review message: what approval funds, and for a proposal or amendment the finished product's
    rough total, which approval doesn't fund."""
    topup = revision.topup
    if topup is not None:
        # A top-up request: what it adds, the total that makes, and how much of the budget is used.
        used = f"{format_cents(topup.spent_cents)} of {format_cents(topup.ceiling_cents)}"
        return [
            {"type": "mrkdwn", "text": f"*Asks for:*\n{format_cents(topup.topup_cents or 0)} more"},
            {"type": "mrkdwn", "text": f"*New total:*\n{format_cents(revision.budget_requested_cents)}"},
            {"type": "mrkdwn", "text": f"*Spent when asked:*\n{used}"},
        ]
    label = "Proof of concept" if revision.kind is RevisionKind.PROPOSAL else "Requested budget"
    fields = [{"type": "mrkdwn", "text": f"*{label}:*\n{format_cents(revision.budget_requested_cents)}"}]
    if revision.kind is not RevisionKind.COMPLETION and revision.full_budget_cents:
        amount = format_cents(revision.full_budget_cents)
        fields.append({"type": "mrkdwn", "text": f"*Finished product (not requested yet):*\n~{amount}"})
    return fields


def _review_message(project: Project, revision: ProjectRevision) -> tuple[list[dict], str]:
    """The Approve/Reject review message for `revision`, posted in the reviewers-only channel. The buttons' `value`
    carries the revision id, per `docs/SPEC.md`, so `/slack/interactions` knows which revision a click is about."""
    stage = _stage_label(revision)
    header = f"*{stage}: {_escape_mrkdwn(project.title)}* (revision {revision.number})"
    # The message's top-level `text` (notification/preview fallback) isn't parsed as mrkdwn, so the raw
    # title is fine here -- see `_escape_mrkdwn`'s docstring.
    text = f"{stage}: {project.title} (revision {revision.number})"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "section", "fields": _budget_fields(revision)},
        {
            "type": "section",
            # The application's one-sentence summary, when it has one: what reviewers should read first. For a top-up
            # request, why the team needs more and what they've done.
            "text": {"type": "mrkdwn", "text": _review_excerpt(revision)},
        },
        {
            "type": "actions",
            "block_id": "review_actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": "approve",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "value": str(revision.id),
                },
                {
                    "type": "button",
                    "action_id": "reject",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Reject"},
                    "value": str(revision.id),
                },
            ],
        },
    ]
    if revision.kind is not RevisionKind.COMPLETION:
        # Above the buttons: they stay the message's last block.
        link = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}"
        note = f"Approve here grants the amount asked for. To grant less or more, approve on <{link}|the project page>."
        if revision.kind is RevisionKind.PROPOSAL and providers.enabled(get_settings()):
            note += " On that page you also choose where its jobs run, with the approval or after it."
        blocks.insert(-1, {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    if project.slack_channel_id:
        note = f"Only reviewers are in this channel. Talk with the team in <#{project.slack_channel_id}>."
        blocks.insert(-1, {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    return blocks, text


def _review_excerpt(revision: ProjectRevision) -> str:
    topup = revision.topup
    if topup is None:
        return _escape_mrkdwn(_write_up_excerpt(revision.summary or revision.write_up))
    text = f"*Why:* {_escape_mrkdwn(_write_up_excerpt(topup.topup_reason or ''))}"
    if topup.body:
        text += f"\n*Progress:* {_escape_mrkdwn(_write_up_excerpt(topup.body))}"
    if topup.links:
        text += f"\n*Published work:* {len(topup.links)} on the project page"
    return text


def _team_notice(project: Project, revision: ProjectRevision) -> tuple[list[dict], str]:
    """The team channel's line saying `revision` is in review. `notify_decision` later replaces it with the outcome."""
    stage = _stage_label(revision)
    header = f"*{stage}: {_escape_mrkdwn(project.title)}* (revision {revision.number})"
    status = "Submitted. Reviewers are reading it and will ask any questions here. Their decision shows here too."
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": header}},
        {"type": "section", "text": {"type": "mrkdwn", "text": status}},
    ]
    return blocks, f"{stage}: {project.title} (revision {revision.number}) is submitted for review."


def notify_revision_submitted(
    session: Session,
    slack_client: SlackClient,
    weave_client: WeaveClient,
    *,
    revision: ProjectRevision,
    feed_channel_id: str | None,
) -> None:
    """Ensure the project's channel exists, invite the team, and post the review message for a just-
    submitted revision -- proposal, amendment or completion alike. Posts one line to the feed channel
    only for a brand-new project's first proposal (`docs/SPEC.md`: "for new proposals").

    Idempotent: does nothing beyond `ensure_channel`'s own idempotent invite if this revision's message
    has already been posted (`revision.slack_message_ts` set).
    """
    # Lock the revision row until the caller commits, so the submission's own job and the reconcile can't both see
    # no message and both post one.
    session.refresh(revision, with_for_update=True)
    project = revision.project
    channel_id = ensure_channel(session, slack_client, weave_client, project=project)

    if revision.slack_message_ts is not None:
        return

    # The review message, with its buttons, goes to the reviewers-only channel; the team's channel gets a notice.
    review_channel_id = ensure_review_channel(session, slack_client, weave_client, project=project)
    blocks, text = _review_message(project, revision)
    ts = slack_client.post_message(review_channel_id, blocks=blocks, text=text)
    revision.slack_message_channel_id = review_channel_id
    revision.slack_message_ts = ts
    session.flush()

    notice_blocks, notice_text = _team_notice(project, revision)
    try:
        # Once: only the last copy would turn into the outcome, and the other would ask for a review forever.
        revision.slack_team_message_ts = slack_client.post_message_once(
            channel_id, blocks=notice_blocks, text=notice_text
        )
        session.flush()
    except SlackError:
        # As for the feed line below: raising would roll back the review message's ts, and a retry would post it
        # again. The team still sees the review on the project page.
        logger.exception("krater.slack team notice for revision %s failed; not retried", revision.id)

    if (
        revision.kind is RevisionKind.COMPLETION
        and result_archive.enabled()
        and result_archive.needs_final_run(session, project)
    ):
        reminder = result_archive.REMINDER
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": reminder}}]
        try:
            slack_client.post_message_once(channel_id, blocks=blocks, text=reminder)
        except SlackError:
            logger.exception("krater.slack final run reminder for project %s failed; not retried", project.id)

    if feed_channel_id and revision.kind is RevisionKind.PROPOSAL and revision.number == 1:
        feed_block_text = f"New Ganymede proposal: *{_escape_mrkdwn(project.title)}*"
        feed_fallback_text = f"New Ganymede proposal: {project.title}"
        try:
            slack_client.post_message_once(
                feed_channel_id,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": feed_block_text}}],
                text=feed_fallback_text,
            )
        except SlackError:
            # The review message is in Slack already. Raising would roll back its ts, and a retry would post it
            # again. The feed line only gives visibility, so log it and go on.
            logger.exception("krater.slack feed line for revision %s failed; not retried", revision.id)


def _outcome_label(revision: ProjectRevision, hold: str | None = None) -> str:
    if revision.outcome is RevisionOutcome.APPROVED:
        if hold is not None and revision.kind is not RevisionKind.COMPLETION:
            # Approved, but its budget waits: on an admin clearing a funding hold, or on Weave clearing the team.
            return f":white_check_mark: Approved · {hold.lower()}"
        return ":white_check_mark: Approved"
    if revision.outcome is RevisionOutcome.REJECTED:
        return ":x: Rejected"
    return revision.outcome.value  # pragma: no cover -- superseded/pending never reach here


def _latest_reject_reason(revision: ProjectRevision) -> str | None:
    rejecting = [review for review in revision.reviews if review.decision is ReviewDecision.REJECT]
    if not rejecting:
        return None
    return max(rejecting, key=lambda review: review.created_at).reason


def _grant_reason(revision: ProjectRevision) -> str | None:
    """Why the approvers granted another amount: the reason on the approval that chose the amount granted. An admin
    override keeps its reason in the audit log and posts it as its own notice, so there is none here then."""
    choosing = [
        review
        for review in revision.reviews
        if review.decision is ReviewDecision.APPROVE and review.budget_cents == revision.budget_approved_cents
    ]
    if not choosing:
        return None
    return max(choosing, key=lambda review: review.created_at).reason


def _noun(revision: ProjectRevision) -> str:
    """What was decided, in a sentence."""
    if revision.kind is RevisionKind.COMPLETION:
        return "completion write-up"
    if revision.kind is RevisionKind.AMENDMENT:
        return "top-up request" if revision.topup is not None else "amendment"
    return "proposal"


def _decision_details(revision: ProjectRevision) -> tuple[str | None, str | None]:
    """The line on the amount, when the approvers granted another one than was asked for, and the reason to show."""
    if revision.outcome is not RevisionOutcome.APPROVED or not revision.granted_other_amount:
        return None, _latest_reject_reason(revision)
    what = "a new total of " if revision.kind is RevisionKind.AMENDMENT else ""
    of_the = ", more than the" if revision.granted_more else " of the"
    granted = (
        f"Approved for {what}{format_cents(revision.budget_approved_cents)}{of_the} "
        f"{format_cents(revision.budget_requested_cents)} asked for."
    )
    return granted, _grant_reason(revision)


def _detail_blocks(granted: str | None, reason: str | None) -> list[dict]:
    blocks = _text_block(f"*Budget:* {granted}") if granted else []
    return blocks + (_text_block(f"*Reason:* {_escape_mrkdwn(reason)}") if reason else [])


def _outcome_message(revision: ProjectRevision, hold: str | None) -> tuple[list[dict], str]:
    """What the review message and the team's notice turn into. Neither has the Approve/Reject buttons: Slack has no
    disabled state for one, so dropping the `actions` block is the equivalent."""
    project = revision.project
    stage = _stage_label(revision)
    granted, reason = _decision_details(revision)
    blocks = [
        *_text_block(f"*{stage}: {_escape_mrkdwn(project.title)}* (revision {revision.number})"),
        *_text_block(f"*Outcome:* {_outcome_label(revision, hold)}"),
        *_detail_blocks(granted, reason),
    ]
    # Top-level fallback text isn't parsed as mrkdwn -- the raw title is fine here.
    text = f"{stage} for {project.title}: {_outcome_label(revision, hold)}"
    return blocks, f"{text}. {granted}" if granted else text


#: Said with an approval that chose no place, such as Slack's. It names no provider: the team reads it too.
NO_SOURCE = "A reviewer or admin still has to choose where its jobs run."


def _decision_message(
    session: Session, revision: ProjectRevision, hold: str | None, *, mention: str | None = None
) -> tuple[list[dict], str]:
    """The decision as a message of its own, which Slack tells people about, as it doesn't for an edited one."""
    project = revision.project
    granted, reason = _decision_details(revision)
    if revision.outcome is RevisionOutcome.APPROVED:
        icon, result = ":white_check_mark:", "is approved"
        if revision.kind is not RevisionKind.COMPLETION:
            if granted is None and not grants.partner_funded(session, project):
                total = "a new total of " if revision.kind is RevisionKind.AMENDMENT else ""
                result += f" for {total}{format_cents(revision.approved_budget_cents)}"
            if hold is not None:
                result += f" ({hold.lower()})"
        result += "."
    else:
        icon, result = ":x:", "was not approved."
        if revision.kind is not RevisionKind.AMENDMENT:
            result += " The team can edit it and submit it again."
    no_source = revision.kind is RevisionKind.PROPOSAL and provider_settings.needs_source(session, project)
    noun = _noun(revision)
    who = f"<@{mention}> " if mention else ""
    link = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}"
    blocks = [
        *_text_block(f"{icon} {who}The {noun} for *{_escape_mrkdwn(project.title)}* {result}"),
        *_detail_blocks(granted, reason),
        *(_text_block(f"{NO_SOURCE} Until then it can't run any.") if no_source else []),
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"<{link}|On the project page>"}]},
    ]
    parts = (f"The {noun} for {project.title} {result}", granted, NO_SOURCE if no_source else None)
    return blocks, " ".join(part for part in parts if part)


def _show_outcome(
    slack_client: SlackClient, channel_id: str, ts: str, revision: ProjectRevision, hold: str | None
) -> SlackError | None:
    """Turn the message at `ts` into `revision`'s outcome. Never raises, so it can't keep the decision itself from being
    posted: returns the error if trying again may help, and `None` for a message or channel that's gone."""
    blocks, text = _outcome_message(revision, hold)
    try:
        slack_client.update_message(channel_id, ts, blocks=blocks, text=text)
    except SlackError as exc:
        logger.warning("krater.slack couldn't show the outcome of revision %s in %s: %s", revision.id, channel_id, exc)
        gone = isinstance(exc, SlackChannelMissingError) or getattr(exc, "code", None) == "message_not_found"
        return None if gone else exc
    return None


def _tell_reviewers(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, revision: ProjectRevision, hold: str | None
) -> SlackError | None:
    """The reviewers' side of `notify_decision`. Returns the error of an edit worth trying again."""
    project = revision.project
    channel_id = revision.slack_message_channel_id
    failed_edit = None
    if channel_id is not None and revision.slack_message_ts is not None:
        failed_edit = _show_outcome(slack_client, channel_id, revision.slack_message_ts, revision, hold)
    if revision.slack_review_decision_at is not None:
        return failed_edit
    # From before reviewer channels, the review message is in the team's channel, which gets one message, not two.
    in_team_channel = channel_id is not None and channel_id == project.slack_channel_id
    if not in_team_channel and not project.slack_review_channel_archived:
        blocks, text = _decision_message(session, revision, hold)
        try:
            if channel_id is None:  # the submission never reached Slack, or not as far as Krater knows
                channel_id = ensure_review_channel(session, slack_client, weave_client, project=project)
            slack_client.post_message(channel_id, blocks=blocks, text=text)
        except SlackChannelMissingError:
            # Someone deleted it. The next submission makes a new one; a decision alone isn't worth one.
            logger.warning("krater.slack reviewer channel for revision %s is gone; not told", revision.id)
    revision.slack_review_decision_at = datetime.now(UTC)
    return failed_edit


def _tell_team(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, revision: ProjectRevision, hold: str | None
) -> SlackError | None:
    """The team's side of `notify_decision`: its message mentions the lead. Returns the error of an edit worth trying
    again."""
    project = revision.project
    if project.slack_channel_archived:
        revision.slack_team_decision_at = revision.slack_team_decision_at or datetime.now(UTC)
        return None
    failed_edit = None
    if project.slack_channel_id is not None and revision.slack_team_message_ts is not None:
        ts = revision.slack_team_message_ts
        failed_edit = _show_outcome(slack_client, project.slack_channel_id, ts, revision, hold)
    if revision.slack_team_decision_at is not None:
        return failed_edit
    lead = project.submitter.slack_user_id
    blocks, text = _decision_message(session, revision, hold, mention=lead)
    channel_id = project.slack_channel_id
    if channel_id is None:
        channel_id = ensure_channel(session, slack_client, weave_client, project=project)
    try:
        slack_client.post_message(channel_id, blocks=blocks, text=text)
    except SlackChannelMissingError:
        channel_id = ensure_channel(session, slack_client, weave_client, project=project)
        slack_client.post_message(channel_id, blocks=blocks, text=text)
    revision.slack_team_decision_at = datetime.now(UTC)
    return failed_edit


def notify_decision(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, revision: ProjectRevision
) -> None:
    """Tell the reviewers' and the team's channel that `revision` was approved or rejected: a new message in each, once,
    and its review message and the team's notice show the outcome from then on.

    The two channels don't wait for each other: what fails in one is raised only after the other was told. Commits after
    each, so another try (the job's own, or `sync_missed_decisions`) never posts again where it was posted.

    Safe to call for any revision: a no-op without a decision, and for an admin's test project, which has no channels.
    """
    if revision.outcome not in (RevisionOutcome.APPROVED, RevisionOutcome.REJECTED) or revision.project.admin_test:
        return
    failures: list[Exception] = []
    for tell in (_tell_reviewers, _tell_team):
        try:
            # Locked until the commit, so the decision's own job and the reconcile can't both post it.
            session.refresh(revision, with_for_update=True)
            project = revision.project
            hold = funding_holds.approval_label(
                project,
                verification_held=grants.pending(session, project) is not None,
                ospool=ospool_grants.for_project(session, project) is not None,
                # Posted to the project's own channels, which only its team and reviewers read.
                ospool_named=ospool_grants.names_ospool(None, project),
            )
            failed_edit = tell(session, slack_client, weave_client, revision, hold)
            session.commit()
        except (SlackError, WeaveUnavailableError) as exc:
            logger.exception("krater.slack %s for revision %s failed", tell.__name__.strip("_"), revision.id)
            session.rollback()
            failures.append(exc)
        else:
            if failed_edit is not None:
                failures.append(failed_edit)
    if failures:
        raise failures[0]


def post_admin_override(
    slack_client: SlackClient,
    *,
    project: Project,
    action: str,
    actor_name: str,
    reason: str | None,
    extra: str | None = None,
) -> None:
    """Post an admin-override notice to `project`'s channel, per `docs/SPEC.md` "Admin overrides"
    ("Overrides are posted in the project's channel so reviewers can see them"). A no-op if the project
    has no channel yet (e.g. an admin withdrawing a project still in `draft`)."""
    if project.slack_channel_id is None:
        return

    block_lines = [f":rotating_light: Admin override by *{_escape_mrkdwn(actor_name)}*: `{action}`"]
    fallback_lines = [f"Admin override by {actor_name}: {action}"]
    if extra:
        block_lines.append(_escape_mrkdwn(extra))
        fallback_lines.append(extra)
    if reason:
        block_lines.append(f"*Reason:* {_escape_mrkdwn(reason)}")
        fallback_lines.append(f"Reason: {reason}")
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(block_lines)}}]
    slack_client.post_message(project.slack_channel_id, blocks=blocks, text="\n".join(fallback_lines))


def post_application_edit(
    slack_client: SlackClient, *, project: Project, actor_name: str, change: str, reason: str
) -> None:
    """Tell `project`'s channel that a reviewer edited its submitted application (`krater.services.application_edits`):
    who, what and why, so the team and the other reviewers know the text changed. A no-op without a channel."""
    if project.slack_channel_id is None:
        return
    lines = [
        f":pencil2: *{_escape_mrkdwn(actor_name)}* edited the application of *{_escape_mrkdwn(project.title)}*.",
        _escape_mrkdwn(change),
        f"*Reason:* {_escape_mrkdwn(reason)}",
    ]
    text = f"{actor_name} edited the application of {project.title}. {change} Reason: {reason}"
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}]
    slack_client.post_message(project.slack_channel_id, blocks=blocks, text=text)


def _archive_on(project: Project) -> datetime | None:
    """When `project`'s channels are due to be archived: `ARCHIVE_AFTER` after it finished. `None` for a project
    finished before Krater recorded when, which is due now."""
    return project.finished_at + ARCHIVE_AFTER if project.finished_at is not None else None


def announce_archive(session: Session, slack_client: SlackClient, *, project: Project) -> None:
    """Tell `project`'s open channels, just after it finished, when they'll be archived. A no-op unless it's
    `completed`/`withdrawn` with a date to give. Called once, from the job its finish defers."""
    if project.status not in (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN):
        return
    due = _archive_on(project)
    if due is None:
        return
    finished = "completed" if project.status is ProjectStatus.COMPLETED else "withdrawn"
    when = f"{due:%B} {due.day}, {due:%Y}"
    text = (
        f"This project is {finished}. Krater archives this channel on {when}: it stays readable and searchable, "
        "but nobody can post in it after that."
    )
    files_on = project.files_delete_on
    if files_on is not None and compute_watch.has_compute_files(session, project):
        archived = result_archive.is_kept(session, project)
        copy = f"and {result_archive.TEAM_NOTICE}" if archived else "and keeps no copy"
        # Said apart: the copy that admins keep, and the download, are of the results only.
        images = (
            " The images it built for the project's jobs go too."
            if compute_watch.has_job_images(session, project)
            else ""
        )
        text += (
            f" Krater deletes the project's checkpoints and outputs on {files_on:%B} {files_on.day}, {files_on:%Y}, "
            f"{copy}: download what you want to keep before then (`krater download`, or each job's "
            f"page).{images}"
        )
        if archived and result_archive.needs_final_run(session, project):
            text += f" {result_archive.REMINDER}"
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    channels = [
        (project.slack_channel_id, project.slack_channel_archived),
        (project.slack_review_channel_id, project.slack_review_channel_archived),
    ]
    for channel_id, archived in channels:
        if channel_id is None or archived:
            continue
        try:
            slack_client.post_message(channel_id, blocks=blocks, text=text)
        except SlackError:
            # Only a heads-up: the archive itself still happens on time.
            logger.exception("krater.slack archive notice for project %s failed; not retried", project.id)


def archive_project_channel(
    session: Session, slack_client: SlackClient, *, project: Project, now: datetime | None = None
) -> None:
    """Archive `project`'s channels (the team's and the reviewers') once it has been `completed`/`withdrawn` for
    `ARCHIVE_AFTER`. Idempotent: a no-op for a project that isn't finished or isn't due yet, and for a channel it
    doesn't have or that's already archived, so it's safe to re-run from the periodic reconcile, which is what
    archives them on time."""
    if project.status not in (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN):
        return
    due = _archive_on(project)
    if due is not None and (now or datetime.now(UTC)) < due:
        return
    if project.slack_channel_id is not None and not project.slack_channel_archived:
        _archive(slack_client, project, project.slack_channel_id)
        project.slack_channel_archived = True
        session.flush()
    if project.slack_review_channel_id is not None and not project.slack_review_channel_archived:
        _archive(slack_client, project, project.slack_review_channel_id)
        project.slack_review_channel_archived = True
        session.flush()


def _archive(slack_client: SlackClient, project: Project, channel_id: str) -> None:
    try:
        slack_client.archive_channel(channel_id)
    except SlackChannelMissingError:
        # Nothing left to archive. Counted as done, or every reconcile would try it again.
        logger.warning("krater.slack channel %s of project %s is already gone from Slack", channel_id, project.id)


# --------------------------------------------------------------------------------------------------
# Periodic reconcile: invite newly-added reviewers, post missed budget notifications, catch missed
# archives. See `krater/worker/app.py`'s `slack_reconcile` periodic task.
# --------------------------------------------------------------------------------------------------


def sync_reviewer_invites(session: Session, slack_client: SlackClient, weave_client: WeaveClient) -> None:
    """Invite every current Ganymede reviewer to every open (non-archived) project channel, and keep each open
    reviewer channel to the reviewers who aren't on its team (`_sync_review_channel_members`). The extra members
    (`slack_extra_member_ids`) are invited to both, with or without any reviewers.

    `docs/SPEC.md`: "When someone gets the reviewer role in Weave, they get invited to open project
    channels by a periodic job". Reviewers are the active users Weave's directory lists with the role.
    Safe to re-run: inviting an existing member is a no-op (see `SlackClient.invite_users`). A channel
    Slack refuses (archived or left by hand, say) is logged and skipped so it doesn't hold up every
    other channel.
    """
    reviewer_ids = _reviewer_slack_ids(session, weave_client)
    if not reviewer_ids and not get_settings().slack_extra_member_ids:
        return

    stmt = sa.select(Project).where(Project.slack_channel_id.is_not(None), Project.slack_channel_archived.is_(False))
    for project in session.scalars(stmt).all():
        try:
            _invite(slack_client, project.slack_channel_id, reviewer_ids)
        except SlackChannelMissingError:
            if project.status in (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN):
                continue  # left to `archive_project_channel`: a finished project needs no new channel
            try:
                # Budget warnings and decisions go there, so a project in progress gets a new one.
                ensure_channel(session, slack_client, weave_client, project=project)
            except SlackRequestFailedError:
                logger.exception("krater.slack couldn't replace the channel of project %s; continuing", project.id)
        except SlackRequestFailedError:
            logger.exception("krater.slack reviewer invite failed for project %s; continuing", project.id)

    # Reviewer channels: every reviewer not on the team in, and a reviewer who has joined the team out.
    stmt = sa.select(Project).where(
        Project.slack_review_channel_id.is_not(None), Project.slack_review_channel_archived.is_(False)
    )
    for project in session.scalars(stmt).all():
        try:
            _sync_review_channel_members(session, slack_client, project, reviewer_ids)
        except SlackChannelMissingError:
            _forget_review_channel(session, project)
        except SlackRequestFailedError:
            logger.exception("krater.slack reviewer channel sync failed for project %s; continuing", project.id)


def _budget_event_message(event: AuditEvent) -> tuple[list[dict], str]:
    payload = event.payload or {}
    if event.action == AUDIT_GRANT_HELD:
        link = f"{get_settings().base_url.rstrip('/')}/projects/{event.project_id}"
        amount = format_cents(payload.get("amount_cents", 0))
        hold = _funding_hold_label(payload.get("funding_hold"))
        if hold:
            # A funding hold holds every grant whatever the team's verification (`grants._not_cleared`), and Weave
            # isn't asked, so this says nothing about verification.
            text = (
                f":hourglass_flowing_sand: *Budget held*: {amount} of budget is held because the project is {hold}. "
                f"It's added once an admin clears the hold. <{link}|See the project>."
            )
        else:
            text = (
                f":hourglass_flowing_sand: *Budget held*: {amount} of budget is held until every team member has "
                "passed ID verification in Weave (for anyone under 18, with a parent or guardian on the call). "
                f"<{link}|See who it's waiting on>."
            )
    elif event.action == AUDIT_GRANT_RELEASED:
        text = (
            ":white_check_mark: *Budget released*: every team member has passed ID verification in Weave, so the held "
            f"{format_cents(payload.get('amount_cents', 0))} is now this project's to use."
        )
    elif event.action == AUDIT_BUDGET_TEARDOWN:
        text = (
            ":octagonal_sign: *Budget teardown*: this project's machines have been "
            f"torn down. Ceiling: {format_cents(payload.get('ceiling_cents', 0))}, "
            f"spend: {format_cents(payload.get('spend_cents', 0))}."
        )
    elif payload.get("final"):
        text = (
            f":rotating_light: *Final budget warning*: this project has used {payload.get('percent', 0)}% of its "
            f"ceiling ({format_cents(payload.get('spend_cents', 0))} of "
            f"{format_cents(payload.get('ceiling_cents', 0))}). Krater stops every job and machine just before 100%. "
            "Save your work now."
        )
    else:
        text = (
            f":warning: *Budget warning*: this project has used {payload.get('percent', 0)}% of its ceiling "
            f"({format_cents(payload.get('spend_cents', 0))} of {format_cents(payload.get('ceiling_cents', 0))})."
        )
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}], text


def _held_grant_dm(project: Project) -> tuple[list[dict], str]:
    """The direct message to a team member a held grant waits on. The same words for everyone: Krater doesn't keep
    why they aren't cleared (it can say they're under 18), and Weave's page tells them what's left."""
    base = get_settings().base_url.rstrip("/")
    title = _escape_mrkdwn(project.title or "your project")
    verify = weave_links.verification_url()
    where = f"<{verify}|Weave's verification page>" if verify else "Weave's verification page"
    text = (
        f":hourglass_flowing_sand: *<{base}/projects/{project.id}|{title}>* is approved, but its budget is held until "
        "every team member has passed ID verification in Weave, you included. Anyone under 18 also needs a parent or "
        f"guardian's consent in Weave, and the guardian joins the call. See what's left on {where}. Krater adds the "
        "budget within a few minutes of the last check passing."
    )
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}], text


def _dm_waiting_members(session: Session, slack_client: SlackClient, event: AuditEvent, project: Project) -> None:
    """DM each team member a held grant waits on (`waiting_on`, Patchwork IDs), once. A member without a Slack id, or
    one whose message fails, is skipped and logged: the channel post and the project page still say it. Raising would
    undo the record of that channel post, and the next run would post it again."""
    subs = (event.payload or {}).get("waiting_on") or []
    if not subs:
        return
    blocks, text = _held_grant_dm(project)
    for user in session.scalars(sa.select(User).where(User.weave_sub.in_(subs))):
        slack_id = user.slack_user_id
        if not slack_id:
            continue
        try:
            slack_client.post_message_once(slack_id, blocks=blocks, text=text)
        except SlackError:
            logger.exception("krater.slack held-grant DM to %s for project %s failed; continuing", user.id, project.id)


def sync_budget_notifications(session: Session, slack_client: SlackClient) -> None:
    """Post every not-yet-posted `budget_warning`/`budget_teardown` `AuditEvent`, and every held or released
    budget grant (`krater.services.grants`), to its project's channel, and record it in `SlackNotification` so it's
    never posted twice. A held grant also DMs each team member it waits on.

    These events are written by `krater.services.budget_alerts` with `actor=None` (a
    system process, not a request), so nothing calls this synchronously the way `notify_decision`/
    `post_admin_override` are: the periodic reconcile and the compute scheduler task post them. The caller commits.
    """
    # Both callers can run at once; the lock (held until the caller commits) keeps them from posting one event twice.
    session.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('krater.budget_notifications'))"))
    already_posted = sa.select(SlackNotification.audit_event_id)
    stmt = (
        sa.select(AuditEvent)
        .where(
            AuditEvent.action.in_(
                (AUDIT_BUDGET_WARNING, AUDIT_BUDGET_TEARDOWN, AUDIT_GRANT_HELD, AUDIT_GRANT_RELEASED)
            ),
            AuditEvent.project_id.is_not(None),
            AuditEvent.project_id.not_in(_ADMIN_TESTS),
            AuditEvent.id.not_in(already_posted),
        )
        .order_by(AuditEvent.created_at, AuditEvent.id)
    )
    for event in list(session.scalars(stmt)):
        project = session.get(Project, event.project_id)
        if project is None or project.slack_channel_id is None:
            # Nothing to post to yet -- try again next reconcile tick once a channel exists.
            continue
        if project.slack_channel_archived:
            # The project finished; nobody reads its channel. Mark it handled so it isn't retried forever.
            session.add(SlackNotification(audit_event_id=event.id))
            session.flush()
            continue
        blocks, text = _budget_event_message(event)
        try:
            slack_client.post_message(project.slack_channel_id, blocks=blocks, text=text)
        except SlackRequestFailedError:
            # One channel Slack refuses (archived by hand, bot kicked) mustn't hold up every other notice.
            logger.exception("krater.slack budget notice %s for project %s failed; continuing", event.id, project.id)
            continue
        except SlackUnavailableError:
            session.commit()  # what was posted before this stays recorded, or the next run would post it again
            raise
        if event.action == AUDIT_GRANT_HELD:
            # After the channel post, so a retried event doesn't DM twice.
            _dm_waiting_members(session, slack_client, event, project)
        session.add(SlackNotification(audit_event_id=event.id))
        session.flush()


#: Notices about one member's job or box, posted to its project's channel mentioning its owner.
BOX_NOTICES = (
    AUDIT_BOX_STOPPED,
    AUDIT_BOX_DESTROY_SOON,
    AUDIT_BOX_DESTROYED,
    AUDIT_BOX_SAVE_FAILING,
    AUDIT_TRANSFER_WARNING,
    AUDIT_JOB_ENDED,
    AUDIT_JOB_IDLE,
    AUDIT_CHECKPOINT_OVERDUE,
    AUDIT_CLUSTER_LOST,
    AUDIT_CLUSTER_BACK,
)
#: How each ended state reads in a job-ended notice.
_ENDED = {
    "succeeded": (":white_check_mark:", "Job finished"),
    "failed": (":x:", "Job failed"),
    "cancelled": (":heavy_minus_sign:", "Job cancelled"),
}


def _owner(session: Session, slack_client: SlackClient, event: AuditEvent) -> str:
    """The mention of whoever's job or box a notice is about."""
    owner_id = (event.payload or {}).get("owner_id")
    owner = session.get(User, uuid.UUID(owner_id)) if owner_id else None
    slack_id = owner.slack_user_id if owner is not None else None
    # Without a Slack id there is no name to fall back on: Krater stores none (docs/weave-integration.md).
    owner_label = "Box owner" if event.action.startswith("compute_box_") else "Job owner"
    return f"<@{slack_id}>" if slack_id else owner_label


def _plain(text: str) -> str:
    """Links as their words, for the notification."""
    return re.sub(r"<[^|>]*\|([^>]*)>", r"\1", text)


def _job_message(session: Session, slack_client: SlackClient, events: list[AuditEvent], project: Project):
    """One message for several notices (`krater.services.job_notices`)."""
    page = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/compute"

    def name(event: AuditEvent) -> str:
        payload = event.payload
        return f"<{page}/{payload.get('job_id', '')}|{_escape_mrkdwn(payload.get('job_name', 'a job'))}>"

    said = job_notices.text(
        events,
        who=_owner(session, slack_client, events[0]),
        name=name,
        money=format_cents,
        escape=_escape_mrkdwn,
    )
    if said is None:
        return _box_message(session, slack_client, events[-1], project)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": each}} for each in said], _plain(" ".join(said))


def _box_message(session: Session, slack_client: SlackClient, event: AuditEvent, project: Project):
    payload = event.payload or {}
    who = _owner(session, slack_client, event)
    name = _escape_mrkdwn(payload.get("job_name", "a box"))
    link = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/compute/{payload.get('job_id', '')}"
    hours = payload.get("destroy_after_hours")
    # Since 2026-11-18 a box's saved /workspace outlives it (`krater.services.workspaces`); older notices name none.
    workspace = _escape_mrkdwn(payload.get("workspace_name") or payload.get("job_name", "this box"))
    files = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/files"
    kept = (
        f"Its saved /workspace stays in Krater as the workspace *{workspace}*: continue it in a new box, or "
        f"<{files}|download it>."
    )
    if event.action == AUDIT_JOB_ENDED:
        icon, title = _ENDED.get(payload.get("state", ""), (":information_source:", "Job ended"))
        reason = (payload.get("reason") or "").strip()
        spent = format_cents(payload.get("spend_cents") or 0)
        parts = payload.get("cost_parts") or {}
        split = (
            f" (GPU {format_cents(parts.get('gpu', 0))}, disk {format_cents(parts.get('disk', 0))}, "
            f"data {format_cents(parts.get('data', 0))})"
            if parts and payload.get("spend_cents")
            else ""
        )
        on = f" on {payload['machines']} machines" if payload.get("machines") else ""
        unsaved = (payload.get("unsaved") or "").strip()  # `krater.services.saved_files.notice`
        if unsaved and payload.get("state") == "succeeded":
            icon = ":warning:"
            title += ", but files weren't saved" if payload.get("unsaved_certain") else ", but files may be missing"
        text = (
            f"{icon} *{title}*: {who}, *{name}*{on}"
            + (f": {_escape_mrkdwn(reason)}" if reason and payload.get("state") != "succeeded" else ".")
            + (f" {_escape_mrkdwn(unsaved)}" if unsaved else "")
            + f" It cost about {spent}{split}. "
            + (f"<{link}|See what was saved and how to go on>." if unsaved else f"<{link}|See its results and log>.")
        )
    elif event.action == AUDIT_CLUSTER_LOST:
        text = (
            f":warning: *Machine lost*: {who}, *{name}* lost machine {payload.get('number')} of "
            f"{payload.get('machines')}. Its command stopped on every machine. Krater gets another machine and starts "
            f"it again from the last checkpoint that all machines have. You don't need to do anything. "
            f"<{link}|See the job>."
        )
    elif event.action == AUDIT_CLUSTER_BACK:
        minutes = int(payload.get("minutes") or 0)
        took = f"after {minutes} minute{'' if minutes == 1 else 's'}" if minutes else "within a minute"
        text = (
            f":arrow_forward: *Running again*: {who}, *{name}* runs again on all {payload.get('machines')} machines, "
            f"{took}. <{link}|See the job>."
        )
    elif event.action == AUDIT_JOB_IDLE:
        hourly = f"${(payload.get('hourly_microusd') or 0) / 1_000_000:.2f}/h"
        span = f"under 5% use for {payload.get('minutes', 0)} minutes"
        idle, machines = payload.get("idle_machines") or [], payload.get("machines")
        if not idle:
            said = (
                f"*{name}*'s GPU has been {span} while the machine bills {hourly}. It may not be using the GPU, or it "
                "may be stuck."
            )
        elif len(idle) == machines:
            said = (
                f"the GPUs of all {machines} machines of *{name}* have been {span} while the machines bill {hourly} "
                "together. The job may not be using them, or it may be stuck."
            )
        elif len(idle) == 1:
            said = (
                f"the GPU of 1 of the {machines} machines of *{name}* (machine {idle[0]}) has been {span} while that "
                f"machine bills {hourly}. The job may not be using it, or it may be stuck."
            )
        else:
            numbers = f"{', '.join(map(str, idle[:-1]))} and {idle[-1]}"
            said = (
                f"the GPUs of {len(idle)} of the {machines} machines of *{name}* (machines {numbers}) have been {span} "
                f"while those bill {hourly} together. The job may not be using them, or it may be stuck."
            )
        text = (
            f":hourglass: *GPU idle*: {who}, {said} <{link}|Check its log>, and cancel it if it isn't doing what you "
            "expect."
        )
    elif event.action == AUDIT_CHECKPOINT_OVERDUE:
        ago = payload.get("minutes_ago")
        when = f"for {ago} minutes" if ago is not None else "yet"
        gap = payload.get("gap_minutes")
        saved = f", and has saved about every {gap}" if gap else ""
        text = (
            f":floppy_disk: *Checkpoints not saving*: {who}, *{name}* hasn't stored a checkpoint {when} (it uploads "
            f"every {payload.get('every_minutes', 10)} minutes{saved}). If its machine is outbid and it moves, it "
            f"starts again from its last stored checkpoint. <{link}|Check the job>: it should save to "
            "$KRATER_CHECKPOINT_DIR."
        )
    elif event.action == AUDIT_TRANSFER_WARNING:
        text = (
            f":warning: *Data transfer cost*: {who}, data in and out of *{name}*'s machine has cost "
            f"{format_cents(payload.get('transfer_cents', 0))} so far, {payload.get('percent', 0)}% of this "
            f"project's {format_cents(payload.get('budget_cents', 0))} budget. Vast bills it per GB on top of the "
            f"hourly price. <{link}|Check the job>, and cancel it if that's more than you expected."
        )
    elif event.action == AUDIT_BOX_SAVE_FAILING:
        saved = payload.get("saved_at")
        last = f" The last save that worked began at {_local_time(datetime.fromisoformat(saved))}." if saved else ""
        text = (
            f":warning: *Workspace not saving*: {who}, the last {payload.get('failures', 3)} saves of *{name}*'s "
            f"/workspace failed: {_escape_mrkdwn(payload.get('error', '').rstrip('.'))}.{last} "
            "Work since then is only on the "
            f"machine's disk. <{link}|Check the box>; a full storage quota is freed by deleting old files or "
            f"workspaces on the <{files}|project's Files page>."
        )
    elif event.action == AUDIT_BOX_STOPPED:
        saved = "/workspace is saved" if payload.get("synced") else "/workspace may not have saved"
        disk = payload.get("disk_microusd")  # absent from notices queued before Krater sent it
        cost = (
            f" While it's stopped only its disk bills: ${Decimal(int(disk)) / Decimal(1_000_000):.4f}/h, about "
            f"{format_cents(boxes.per_day_cents(int(disk)))} a day; end it to stop that sooner."
            if disk is not None
            else ""
        )
        at = ""
        if payload.get("stopped_at") and hours:
            when = datetime.fromisoformat(payload["stopped_at"]) + timedelta(hours=int(hours))
            at = f" at {_local_time(when)}"
        text = (
            f":zzz: *Box stopped*: {who}, your box *{name}* stopped ({_escape_mrkdwn(payload.get('reason', ''))}); "
            f"{saved}.{cost} <{link}|Resume it> within {hours} hours, or Krater destroys its machine and disk{at}. "
            f"{kept}"
        )
    elif event.action == AUDIT_BOX_DESTROY_SOON:
        at = f"at {_local_time(datetime.fromisoformat(payload['destroy_at']))}" if payload.get("destroy_at") else "soon"
        text = (
            f":hourglass_flowing_sand: *Box destroyed soon*: {who}, your stopped box *{name}*'s machine and disk "
            f"will be destroyed {at} unless you <{link}|resume it>; anything on the disk outside /workspace "
            f"goes with them. {kept}"
        )
    else:
        stopped = payload.get("stopped_hours", hours)  # older notices have only the limit
        text = (
            f":wastebasket: *Box destroyed*: {who}, your box *{name}* was stopped for {stopped} "
            f"hour{'' if stopped == 1 else 's'}, so its machine "
            f"and disk are gone. {kept}"
        )
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}], _plain(text)


def sync_box_notifications(session: Session, slack_client: SlackClient, *, now: datetime | None = None) -> None:
    """Post every not-yet-posted notice about a job or a box to its project's channel, mentioning its owner, once each
    (`SlackNotification`). Notices about jobs that belong together share a message, which is edited when more of them
    come (`krater.services.job_notices`)."""
    now = now or datetime.now(UTC)
    already_posted = sa.select(SlackNotification.audit_event_id)
    stmt = (
        sa.select(AuditEvent)
        .where(
            AuditEvent.action.in_(BOX_NOTICES),
            AuditEvent.project_id.is_not(None),
            AuditEvent.project_id.not_in(_ADMIN_TESTS),
            AuditEvent.id.not_in(already_posted),
        )
        .order_by(AuditEvent.created_at, AuditEvent.id)
    )
    messages: dict[uuid.UUID, list[job_notices.Message]] = {}
    for event in list(session.scalars(stmt)):
        project = session.get(Project, event.project_id)
        if project is None or project.slack_channel_id is None:
            continue  # no channel yet: try again next tick
        if project.slack_channel_archived:
            # The project finished; nobody reads its channel. Mark it handled so it isn't retried forever.
            session.add(SlackNotification(audit_event_id=event.id))
            session.flush()
            continue
        if project.id not in messages:
            messages[project.id] = job_notices.posted(session, project.id, project.slack_channel_id, now=now)
        if event.action in job_notices.GROUPED:
            job_notices.put(session, event, messages[project.id], now=now)
        else:
            messages[project.id].append(job_notices.Message([event], [event]))
    for project_id, theirs in messages.items():
        project = session.get(Project, project_id)
        for message in theirs:
            if not message.new:
                continue
            try:
                _send(session, slack_client, message, project, now=now)
            except SlackRequestFailedError:
                # One channel Slack refuses (removed, bot kicked) mustn't hold up every other notice: retried next tick.
                logger.exception(
                    "krater.slack notice %s for project %s failed; continuing", message.new[0].id, project_id
                )
                continue
            except SlackUnavailableError:
                session.commit()  # what was posted before this stays recorded, or the next run would post it again
                raise
            session.add_all(SlackNotification(audit_event_id=event.id) for event in message.new)
            session.flush()


def _send(
    session: Session, slack_client: SlackClient, message: job_notices.Message, project: Project, *, now: datetime
) -> None:
    """Post a message, or edit it when it is there. A matter that is new to it is a reply too: an edit tells nobody."""
    channel_id, ts = project.slack_channel_id, message.ts
    if ts is not None:
        blocks, text = _job_message(session, slack_client, message.events, project)
        try:
            slack_client.update_message(channel_id, ts, blocks=blocks, text=text)
        except SlackChannelMissingError:
            raise
        except SlackRequestFailedError:
            # Someone deleted it, or it can't be edited any more: the new notices get a message of their own.
            logger.warning("krater.slack couldn't edit message %s of project %s; posting anew", ts, project.id)
            message.events = list(message.new)
        else:
            message.keep(ts, channel_id, now=now)
            if fresh := message.new_matters():
                blocks, text = _job_message(session, slack_client, fresh, project)
                try:
                    slack_client.post_message(channel_id, blocks=blocks, text=text, thread_ts=ts)
                except SlackRequestFailedError:
                    logger.exception("krater.slack reply to message %s of project %s failed", ts, project.id)
            return
    blocks, text = _job_message(session, slack_client, message.events, project)
    message.keep(slack_client.post_message(channel_id, blocks=blocks, text=text), channel_id, now=now)


def sync_job_ending_messages(session: Session, slack_client: SlackClient, *, now: datetime | None = None) -> None:
    """Message each ended job's submitter from Krater's app, as the org's `dm_job_endings` says (never, failures
    only, or always), once each (`SlackDirectMessage`), on top of the notice in the project's channel. Posted to their
    Slack user id, as the verification reminders are, so it needs no scope beyond `chat:write`."""
    setting = compute_settings.org_limits(session).dm_job_endings
    if setting == DM_NEVER:
        return
    now = now or datetime.now(UTC)
    stmt = (
        sa.select(AuditEvent)
        .where(
            AuditEvent.action == AUDIT_JOB_ENDED,
            AuditEvent.project_id.is_not(None),
            AuditEvent.created_at >= now - DIRECT_MESSAGE_WINDOW,
            AuditEvent.id.not_in(sa.select(SlackDirectMessage.audit_event_id)),
        )
        .order_by(AuditEvent.created_at, AuditEvent.id)
    )
    for event in list(session.scalars(stmt)):
        payload = event.payload or {}
        project = session.get(Project, event.project_id)
        owner = session.get(User, uuid.UUID(payload["owner_id"])) if payload.get("owner_id") else None
        wanted = setting == DM_ALWAYS or payload.get("state") == "failed"
        slack_id = owner.slack_user_id if wanted and owner is not None else None
        if project is not None and slack_id is not None:
            blocks, text = _box_message(session, slack_client, event, project)
            try:
                slack_client.post_message(slack_id, blocks=blocks, text=text)
            except SlackRequestFailedError:
                # Retried until the window closes, without holding up anything else.
                logger.warning("krater.slack job-ended message %s to its submitter failed; retrying", event.id)
                continue
            except SlackUnavailableError:
                session.commit()  # what was posted before this stays recorded, or the next run would post it again
                raise
        session.add(SlackDirectMessage(audit_event_id=event.id))
        session.flush()


def sync_missed_archives(session: Session, slack_client: SlackClient, *, now: datetime | None = None) -> None:
    """Archive the channels of every project that has been `completed`/`withdrawn` for `ARCHIVE_AFTER` (or finished
    before Krater recorded when) and still has one open. This is what archives them, a week after the finish."""
    now = now or datetime.now(UTC)
    stmt = sa.select(Project).where(
        Project.status.in_((ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN)),
        sa.or_(Project.finished_at.is_(None), Project.finished_at <= now - ARCHIVE_AFTER),
        sa.or_(
            sa.and_(Project.slack_channel_id.is_not(None), Project.slack_channel_archived.is_(False)),
            sa.and_(Project.slack_review_channel_id.is_not(None), Project.slack_review_channel_archived.is_(False)),
        ),
    )
    for project in session.scalars(stmt):
        archive_project_channel(session, slack_client, project=project, now=now)


def sync_missed_review_messages(
    session: Session,
    slack_client: SlackClient,
    weave_client: WeaveClient,
    *,
    feed_channel_id: str | None,
    now: datetime | None = None,
) -> None:
    """Post the review message of any submitted, still-pending revision that has none, because the job deferred by
    its submission failed (a bad bot token, Slack down). Runs `notify_revision_submitted`, so the channel, the team
    invite and the feed line for a new project's first proposal come with it.

    Only revisions submitted between `MISSED_REVIEW_MESSAGE_WINDOW` and `MISSED_REVIEW_MESSAGE_GRACE` ago: a newer one
    is left to its own job, and an older one is not posted out of the blue. Each revision is committed on its own, and
    one that Slack refuses (an archived channel, the bot removed) doesn't hold up the others; the step raises at the
    end so the run still counts towards the `slack` alert."""
    now = now or datetime.now(UTC)
    stmt = (
        sa.select(ProjectRevision.id)
        .join(Project, ProjectRevision.project_id == Project.id)
        .where(
            ProjectRevision.outcome == RevisionOutcome.PENDING,
            ProjectRevision.submitted_at < now - MISSED_REVIEW_MESSAGE_GRACE,
            ProjectRevision.submitted_at > now - MISSED_REVIEW_MESSAGE_WINDOW,
            ProjectRevision.slack_message_ts.is_(None),
            Project.status.not_in((ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN)),
        )
        .order_by(ProjectRevision.submitted_at)
    )
    failures: list[SlackError] = []
    for revision_id in session.scalars(stmt).all():
        revision = session.get(ProjectRevision, revision_id)
        try:
            # Re-check under the lock `notify_revision_submitted` takes: a decision made since the select must not get
            # a message with live buttons.
            locked = session.scalars(
                sa.select(ProjectRevision)
                .where(ProjectRevision.id == revision_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            ).one_or_none()
            if locked is None or locked.outcome is not RevisionOutcome.PENDING or locked.slack_message_ts is not None:
                session.rollback()
                continue
            notify_revision_submitted(
                session, slack_client, weave_client, revision=revision, feed_channel_id=feed_channel_id
            )
            session.commit()
        except SlackError as exc:
            logger.exception("krater.slack missed review message for revision %s failed; continuing", revision_id)
            session.rollback()
            failures.append(exc)
    if failures:
        raise failures[0]


def sync_missed_decisions(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, now: datetime | None = None
) -> None:
    """Post each decision that a channel wasn't told of, because its own job was lost or gave up. Only those made
    between `MISSED_REVIEW_MESSAGE_WINDOW` and `MISSED_REVIEW_MESSAGE_GRACE` ago, as for a missed review message.

    One that Slack refuses (a channel archived by hand) is logged and tried again until then, without holding up the
    others or counting towards the `slack` alert; the step raises at the end if Slack or Weave couldn't be reached."""
    now = now or datetime.now(UTC)
    ids = session.scalars(
        sa.select(ProjectRevision.id)
        .join(Project, ProjectRevision.project_id == Project.id)
        .where(
            ProjectRevision.outcome.in_((RevisionOutcome.APPROVED, RevisionOutcome.REJECTED)),
            ProjectRevision.decided_at < now - MISSED_REVIEW_MESSAGE_GRACE,
            ProjectRevision.decided_at > now - MISSED_REVIEW_MESSAGE_WINDOW,
            sa.or_(
                ProjectRevision.slack_review_decision_at.is_(None), ProjectRevision.slack_team_decision_at.is_(None)
            ),
            Project.status != ProjectStatus.WITHDRAWN,
            Project.admin_test.is_(False),
        )
        .order_by(ProjectRevision.decided_at)
    ).all()
    failures: list[Exception] = []
    for revision_id in ids:
        try:
            notify_decision(session, slack_client, weave_client, revision=session.get(ProjectRevision, revision_id))
        except SlackRequestFailedError:
            continue  # `notify_decision` logged it
        except (SlackUnavailableError, WeaveUnavailableError) as exc:
            failures.append(exc)
    if failures:
        raise failures[0]


#: How long after it was posted a progress update is still sent to Slack, if its own job failed.
PROJECT_UPDATE_WINDOW = timedelta(days=3)
_MAX_UPDATE_EXCERPT_LENGTH = 2500


def _published_work(links: list[str]) -> str:
    """The links of an update, one per line. A link is never cut: what doesn't fit is counted."""
    lines, used = [], 0
    for link in links:
        line = f"• {_escape_mrkdwn(link)}"
        if used + len(line) + 1 > _MAX_UPDATE_EXCERPT_LENGTH:
            continue
        used += len(line) + 1
        lines.append(line)
    if left := len(links) - len(lines):
        lines.append(f"and {left} more on the project page" if lines else f"{left} on the project page")
    return "\n".join(["*Published work:*", *lines])


def _update_message(session: Session, slack_client: SlackClient, update: ProjectUpdate) -> tuple[list[dict], str]:
    project = session.get(Project, update.project_id)
    author = session.get(User, update.author_id)
    slack_id = author.slack_user_id if author is not None else None
    who = f"<@{slack_id}>" if slack_id else "a team member"
    title = _escape_mrkdwn(project.title)
    if update.is_topup:
        header = f":moneybag: *Top-up request* on *{title}* from {who}"
        text = f"Top-up request on {project.title}: {format_cents(update.topup_cents or 0)} more"
    else:
        header = f":memo: *Progress update* on *{title}* from {who}"
        text = f"Progress update on {project.title}"
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": header}}]
    if update.body:
        body = update.body.strip()
        if len(body) > _MAX_UPDATE_EXCERPT_LENGTH:
            body = body[:_MAX_UPDATE_EXCERPT_LENGTH].rstrip() + "…"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _escape_mrkdwn(body)}})
    if update.links:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _published_work(update.links)}})
    if update.is_topup:
        ask = (
            f"*Asks for {format_cents(update.topup_cents or 0)} more:* {_escape_mrkdwn(update.topup_reason or '')}\n"
            "Reviewers decide it like an amendment; the outcome shows here."
        )
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": ask}})
    link = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}#updates"
    used = f"Spent {format_cents(update.spent_cents)} of {format_cents(update.ceiling_cents)}"
    if update.ceiling_cents > 0:
        used += f" ({round(update.spent_cents * 100 / update.ceiling_cents)}%)"
    jobs = "1 job or box" if update.jobs_since == 1 else f"{update.jobs_since} jobs and boxes"
    earlier = session.scalar(
        sa.select(sa.func.count())
        .select_from(ProjectUpdate)
        .where(ProjectUpdate.project_id == update.project_id, ProjectUpdate.created_at < update.created_at)
    )
    since = "since the last update" if earlier else "so far"
    context = f"{used} · {jobs} {since} · <{link}|On the project page>"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": context}]})
    return blocks, text


def post_project_update(session: Session, slack_client: SlackClient, *, update_id: uuid.UUID) -> None:
    """Post a progress update to its project's channel, once. Locks the row until the caller commits, so the update's
    own job and the reconcile can't both post it. A project with an archived channel is marked done unposted; one
    with no channel yet is left for the reconcile."""
    update = session.scalars(
        sa.select(ProjectUpdate)
        .where(ProjectUpdate.id == update_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if update is None or update.slack_posted_at is not None:
        return
    project = session.get(Project, update.project_id)
    if project.slack_channel_archived:
        update.slack_posted_at = datetime.now(UTC)
        session.flush()
        return
    if project.slack_channel_id is None:
        return
    blocks, text = _update_message(session, slack_client, update)
    update.slack_message_ts = slack_client.post_message(project.slack_channel_id, blocks=blocks, text=text)
    update.slack_posted_at = datetime.now(UTC)
    session.flush()


def sync_project_updates(session: Session, slack_client: SlackClient, *, now: datetime | None = None) -> None:
    """Post the progress updates whose own job failed, posted between `PROJECT_UPDATE_WINDOW` and
    `MISSED_REVIEW_MESSAGE_GRACE` ago. Each is committed on its own; the step raises at the end if any failed, so the
    run counts towards the `slack` alert."""
    now = now or datetime.now(UTC)
    ids = session.scalars(
        sa.select(ProjectUpdate.id)
        .where(
            ProjectUpdate.slack_posted_at.is_(None),
            ProjectUpdate.created_at < now - MISSED_REVIEW_MESSAGE_GRACE,
            ProjectUpdate.created_at > now - PROJECT_UPDATE_WINDOW,
        )
        .order_by(ProjectUpdate.created_at)
    ).all()
    failures: list[SlackError] = []
    for update_id in ids:
        try:
            post_project_update(session, slack_client, update_id=update_id)
            session.commit()
        except SlackError as exc:
            logger.exception("krater.slack progress update %s failed; continuing", update_id)
            session.rollback()
            failures.append(exc)
    if failures:
        raise failures[0]


def past_project_message(
    session: Session,
    slack_client: SlackClient,
    weave_client: WeaveClient,
    *,
    kind: str,
    target_id: uuid.UUID,
    admin_channel_id: str | None,
) -> None:
    """Slack's side of a project from before Krater (`krater.services.past_projects`). `submitted` goes to the admins'
    alerts channel; `invited` (`target_id` is the invitation), `sent_back` and `published` go to the member. A member
    without a Slack id is skipped, and so is anything that changed since: their page says where it stands."""
    base = get_settings().base_url.rstrip("/")
    if kind == "invited":
        invite = session.get(PastProjectInvite, target_id)
        if invite is None:
            return
        sub = invite.weave_sub
        text = (
            ":frame_with_picture: You're invited to add a project you finished before Krater to Project Ganymede's "
            f"public gallery. <{base}/past-projects|Add it here>. An admin reads it before it goes public."
        )
    else:
        past = session.get(PastProject, target_id)
        if past is None:
            return
        sub = past.created_by.weave_sub
        title = _escape_mrkdwn(past.title)
        page = f"{base}/past-projects/{past.id}"
        if kind == "submitted" and past.submitted_at is not None:
            if admin_channel_id:
                text = f":frame_with_picture: *<{page}|{title}>*, a project from before Krater, waits to be published."
                slack_client.post_message(admin_channel_id, blocks=_text_block(text), text=text)
            return
        if kind == "published" and past.published_at is not None:
            text = f":tada: *<{base}/gallery/{past.id}|{title}>* is in Project Ganymede's public gallery."
        elif kind == "sent_back" and past.review_note:
            note = _escape_mrkdwn(past.review_note[:1000])
            text = f":memo: An admin asked for a change to *<{page}|{title}>* before it goes in the gallery:\n{note}"
        else:
            return
    # From Weave first: someone invited may never have signed in to Krater.
    try:
        record = weave_client.get_user(sub)
    except WeaveUnavailableError:
        record = None
    slack_id = record.slack_id if record is not None else None
    if not slack_id:
        member = session.scalar(sa.select(User).where(User.weave_sub == sub))
        slack_id = member.slack_user_id if member is not None else None
    if slack_id:
        slack_client.post_message(slack_id, blocks=_text_block(text), text=text)


def _local_time(at: datetime) -> str:
    """A time Slack shows each reader in their own time zone, with the UTC one where it can't (a notification)."""
    fallback = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"<!date^{int(at.timestamp())}^{{date_num}} {{time}}|{fallback}>"


def _text_block(text: str) -> list[dict]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


def reconcile(
    session: Session, slack_client: SlackClient, weave_client: WeaveClient, *, feed_channel_id: str | None = None
) -> list[str]:
    """Run every periodic Slack step in order, committing after each so one step's failure doesn't lose the others'
    work. A step that Slack refuses, or that can't reach Weave (the reviewer list comes from Weave's directory), is
    logged and skipped: the next run tries it again. Returns the names of the steps that failed, for the caller to
    count towards the `slack` admin alert."""
    steps = (
        ("sync_reviewer_invites", lambda: sync_reviewer_invites(session, slack_client, weave_client)),
        ("sync_budget_notifications", lambda: sync_budget_notifications(session, slack_client)),
        ("sync_box_notifications", lambda: sync_box_notifications(session, slack_client)),
        ("sync_job_ending_messages", lambda: sync_job_ending_messages(session, slack_client)),
        ("sync_missed_archives", lambda: sync_missed_archives(session, slack_client)),
        (
            "sync_missed_review_messages",
            lambda: sync_missed_review_messages(session, slack_client, weave_client, feed_channel_id=feed_channel_id),
        ),
        ("sync_missed_decisions", lambda: sync_missed_decisions(session, slack_client, weave_client)),
        ("sync_project_updates", lambda: sync_project_updates(session, slack_client)),
    )
    failed = []
    for name, step in steps:
        try:
            step()
        except (SlackError, WeaveUnavailableError):
            logger.exception("krater.slack reconcile step %s failed; continuing", name)
            session.rollback()
            failed.append(name)
        else:
            session.commit()
    return failed


__all__ = [
    "ensure_review_channel",
    "review_channel_name_for",
    "sync_review_channel",
    "AUDIT_BUDGET_TEARDOWN",
    "AUDIT_BUDGET_WARNING",
    "announce_archive",
    "archive_project_channel",
    "channel_name_for",
    "ensure_channel",
    "notify_decision",
    "notify_revision_submitted",
    "post_admin_override",
    "post_project_update",
    "reconcile",
    "sync_budget_notifications",
    "sync_project_updates",
    "sync_missed_archives",
    "sync_missed_decisions",
    "sync_missed_review_messages",
    "sync_reviewer_invites",
]
