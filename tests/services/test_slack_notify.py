"""Channel/message upkeep (`krater.services.slack_notify`), against `FakeSlackClient` -- creation,
invites, idempotency, decision updates, admin overrides, archiving and the periodic reconcile steps.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from krater.models import (
    AuditEvent,
    ComputeSettings,
    FundingHold,
    ProjectRevision,
    ProjectStatus,
    ReviewDecision,
    ReviewSource,
    RevisionOutcome,
)
from krater.services import compute_halt, grants, projects, slack_notify
from krater.services.actor import GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.slack.errors import SlackRequestFailedError, SlackUnavailableError
from krater.slack.fake import FakeSlackClient
from krater.weave import StubWeaveClient, WeaveUnavailableError
from tests.factories import new_project
from tests.services.conftest import add_to_team


def test_ensure_channel_creates_and_invites_the_team(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    member.user.slack_user_id = "U_MEMBER"
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client = FakeSlackClient()

    channel_id = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)

    assert project.slack_channel_id == channel_id
    assert slack_client.channels[channel_id]["name"] == slack_notify.channel_name_for(project)
    assert slack_client.channels[channel_id]["members"] == {"U_MEMBER", "U_REVIEWER"}


def test_ensure_channel_is_idempotent(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client = FakeSlackClient()

    first = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)
    second = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)

    assert first == second
    assert len(slack_client.channels) == 1


def test_notify_revision_submitted_posts_a_review_message_and_a_feed_line(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client = FakeSlackClient()

    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")

    assert revision.slack_message_ts is not None
    channel_id = revision.slack_message_channel_id
    assert (channel_id, revision.slack_message_ts) in slack_client.messages
    review_actions = slack_client.messages[(channel_id, revision.slack_message_ts)]["blocks"][-1]
    assert review_actions["elements"][0]["value"] == str(revision.id)

    feed_messages = [msg for (chan, _ts), msg in slack_client.messages.items() if chan == "C_FEED"]
    assert len(feed_messages) == 1
    assert "Rover" in feed_messages[0]["text"]


def test_notify_revision_submitted_is_idempotent(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client = FakeSlackClient()

    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")

    assert len(slack_client.channels) == 2  # the team's channel and the reviewers'
    assert len(slack_client.messages) == 3  # the review message, the team's notice and the feed line, not doubled


def test_no_feed_line_for_a_resubmission_after_rejection(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        reason="no",
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(project)
    projects.update_draft(db_session, member, project=project, write_up="revised")
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    assert revision.number == 2

    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")

    feed_messages = [msg for (chan, _ts), msg in slack_client.messages.items() if chan == "C_FEED"]
    assert feed_messages == []


def test_no_feed_line_for_an_amendment(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(project)
    projects.start_amendment(db_session, member, project=project)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision

    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")

    feed_messages = [msg for (chan, _ts), msg in slack_client.messages.items() if chan == "C_FEED"]
    assert feed_messages == []


def test_notify_decision_updates_the_message_and_drops_the_buttons(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)

    projects.record_review(
        db_session,
        reviewer,
        revision=revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(revision)
    assert revision.outcome is RevisionOutcome.APPROVED

    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    updated = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    assert not any(block.get("type") == "actions" for block in updated["blocks"])
    assert "Approved" in updated["text"]


def test_notify_decision_says_when_less_was_granted_and_why(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=18_000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)
    posted = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    assert "To grant less or more, approve on" in str(posted["blocks"])

    projects.record_review(
        db_session,
        reviewer,
        revision=revision,
        decision=ReviewDecision.APPROVE,
        reason="A smaller first step.",
        source=ReviewSource.WEB,
        weave_client=weave,
        budget_cents=5_000,
    )
    db_session.refresh(revision)
    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    updated = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    assert "Approved for $50.00 of the $180.00 asked for." in updated["text"]
    assert "*Reason:* A smaller first step." in str(updated["blocks"])


def test_notify_decision_says_an_approval_is_awaiting_funding(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)
    projects.record_review(
        db_session,
        reviewer,
        revision=revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
        funding_hold=FundingHold.AWAITING_FUNDING,
    )
    db_session.refresh(revision)

    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    updated = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    assert "Approved · awaiting funding" in updated["text"]


def test_notify_decision_is_a_no_op_while_still_pending(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)

    before = dict(slack_client.messages)
    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    assert slack_client.messages == before


def test_post_admin_override_posts_to_the_channel(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")

    slack_notify.post_admin_override(
        db_session, slack_client, project=project, action="admin_approve", actor_name="Ana Admin", reason="urgent"
    )

    ((channel_id, _ts), message) = next(iter(slack_client.messages.items()))
    assert channel_id == project.slack_channel_id
    assert "admin_approve" in message["text"]
    assert "Ana Admin" in message["text"]
    assert "urgent" in message["text"]


def test_post_admin_override_is_a_no_op_without_a_channel(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()

    slack_notify.post_admin_override(
        db_session, slack_client, project=project, action="admin_withdraw", actor_name="Ana Admin", reason=None
    )

    assert slack_client.messages == {}


def test_archive_project_channel_is_idempotent(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    project.status = ProjectStatus.WITHDRAWN

    slack_notify.archive_project_channel(db_session, slack_client, project=project)
    assert project.slack_channel_archived is True
    assert slack_client.channels[project.slack_channel_id]["archived"] is True

    # A second call must not re-archive (harmless either way, but proves the guard works).
    slack_client.channels[project.slack_channel_id]["archived"] = False
    slack_notify.archive_project_channel(db_session, slack_client, project=project)
    assert slack_client.channels[project.slack_channel_id]["archived"] is False


def test_archive_project_channel_is_a_no_op_while_not_terminal(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")

    slack_notify.archive_project_channel(db_session, slack_client, project=project)

    assert project.slack_channel_archived is False
    assert slack_client.channels[project.slack_channel_id]["archived"] is False


def test_sync_reviewer_invites_invites_reviewers_to_open_channels(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    reviewer.user.slack_user_id = "U_NEW_REVIEWER"
    db_session.flush()

    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)

    assert "U_NEW_REVIEWER" in slack_client.channels[project.slack_channel_id]["members"]


def test_sync_reviewer_invites_skips_archived_channels(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    project.slack_channel_archived = True
    reviewer.user.slack_user_id = "U_NEW_REVIEWER"
    db_session.flush()

    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)

    assert "U_NEW_REVIEWER" not in slack_client.channels[project.slack_channel_id]["members"]


def _team_invites(
    db_session: Session, weave: StubWeaveClient, project, slack_client: FakeSlackClient | None = None
) -> set[str]:
    slack_client = slack_client or FakeSlackClient()
    channel_id = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)
    return slack_client.channels[channel_id]["members"]


def test_ensure_channel_invites_reviewers_weave_lists_and_leaves_out_inactive_ones(
    db_session: Session, member: Actor, reviewer: Actor, make_actor, weave: StubWeaveClient
) -> None:
    locked_reviewer = make_actor(groups=reviewer.groups, slack_user_id="U_LOCKED")
    weave.set_active(locked_reviewer.user.weave_sub, False)
    plain_member = make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id="U_PLAIN")
    member.user.slack_user_id = "U_MEMBER"
    reviewer.user.slack_user_id = "U_REVIEWER"
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)

    invited = _team_invites(db_session, weave, project)

    assert invited == {"U_MEMBER", "U_REVIEWER"}
    assert plain_member.user.slack_user_id not in invited


def test_ensure_channel_uses_the_slack_id_weave_reports_for_a_reviewer_krater_has_never_seen(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    weave.put_user("PWLNEVERSEEN", name="Nev", email="nev@example.com", roles=["member", "reviewer"], slack_id="U_NEV")
    member.user.slack_user_id = "U_MEMBER"
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)

    assert _team_invites(db_session, weave, project) == {"U_MEMBER", "U_NEV"}


def test_ensure_channel_invites_slack_guests_too_and_leaves_refusals_to_slack(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    # Krater no longer filters by guest status: the live client invites with `force` and skips anyone
    # Slack refuses, so a guest can't stop the rest of the team's invites.
    make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}), slack_user_id="U_GUEST")
    member.user.slack_user_id = "U_MEMBER"
    slack_client = FakeSlackClient()
    slack_client.set_user_info("U_GUEST", is_ultra_restricted=True)
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)

    assert _team_invites(db_session, weave, project, slack_client) == {"U_MEMBER", "U_GUEST"}


def test_ensure_channel_invites_the_team_but_not_pending_invitees(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    teammate = make_actor(slack_user_id="U_TEAMMATE")
    unlinked_teammate = make_actor()
    invitee = make_actor(slack_user_id="U_INVITEE")
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    add_to_team(db_session, project, teammate)
    add_to_team(db_session, project, unlinked_teammate)
    add_to_team(db_session, project, invitee, accepted=False)
    member.user.slack_user_id = "U_MEMBER"

    assert _team_invites(db_session, weave, project) == {"U_MEMBER", "U_TEAMMATE"}


def test_ensure_channel_leaves_out_people_without_a_slack_id_from_weave(
    db_session: Session, member: Actor, reviewer: Actor, make_actor, weave: StubWeaveClient
) -> None:
    # No Slack lookups by email: Krater keeps no emails (patchworklabsorg/krater#7).
    make_actor(groups=reviewer.groups, slack_user_id="U_LINKED")
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    slack_client = FakeSlackClient()

    assert _team_invites(db_session, weave, project, slack_client) == {"U_LINKED"}


def test_sync_reviewer_invites_sees_a_reviewer_role_weave_granted_after_the_channel_exists(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    newcomer = make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id="U_NEWCOMER")

    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)
    assert "U_NEWCOMER" not in slack_client.channels[project.slack_channel_id]["members"]

    weave.set_roles(newcomer.user.weave_sub, ["member", "reviewer"])
    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)

    assert "U_NEWCOMER" in slack_client.channels[project.slack_channel_id]["members"]


def test_sync_reviewer_invites_invites_a_reviewer_by_patch_role_only(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    newcomer = make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id="U_PATCHREVIEWER")
    weave.set_roles(newcomer.user.weave_sub, [], patches={"ganymede": ["krater:reviewer"]})

    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)

    assert "U_PATCHREVIEWER" in slack_client.channels[project.slack_channel_id]["members"]


class _OneBrokenChannelSlackClient(FakeSlackClient):
    def __init__(self) -> None:
        super().__init__()
        self.broken_channel_id: str | None = None

    def invite_users(self, channel_id: str, slack_user_ids: list[str]) -> None:
        if channel_id == self.broken_channel_id:
            raise SlackRequestFailedError("conversations.invite failed: is_archived")
        super().invite_users(channel_id, slack_user_ids)


def test_sync_reviewer_invites_carries_on_past_a_channel_slack_refuses(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    broken = new_project(db_session, member, title="Broken", write_up="w", budget_requested_cents=5000)
    fine = new_project(db_session, member, title="Fine", write_up="w", budget_requested_cents=5000)
    slack_client = _OneBrokenChannelSlackClient()
    broken.slack_channel_id = slack_client.create_channel("ganymede-broken")
    fine.slack_channel_id = slack_client.create_channel("ganymede-fine")
    slack_client.broken_channel_id = broken.slack_channel_id
    db_session.flush()
    reviewer.user.slack_user_id = "U_REVIEWER"

    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)

    assert "U_REVIEWER" in slack_client.channels[fine.slack_channel_id]["members"]


def test_sync_budget_notifications_posts_a_warning_once(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    event = AuditEvent(
        actor_id=None,
        action=slack_notify.AUDIT_BUDGET_WARNING,
        project_id=project.id,
        payload={"ceiling_cents": 5000, "spend_cents": 4000, "percent": 80.0},
    )
    db_session.add(event)
    db_session.flush()

    slack_notify.sync_budget_notifications(db_session, slack_client)
    assert len(slack_client.messages) == 1

    # A second reconcile pass must not post it again.
    slack_notify.sync_budget_notifications(db_session, slack_client)
    assert len(slack_client.messages) == 1


def test_a_held_and_a_released_grant_are_posted_to_the_channel(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    for action in (grants.AUDIT_GRANT_HELD, grants.AUDIT_GRANT_RELEASED):
        db_session.add(AuditEvent(actor_id=None, action=action, project_id=project.id, payload={"amount_cents": 5000}))
        db_session.flush()

    slack_notify.sync_budget_notifications(db_session, slack_client)

    texts = sorted(message["text"] for message in slack_client.messages.values())
    assert len(texts) == 2
    held = next(text for text in texts if "Budget held" in text)
    released = next(text for text in texts if "Budget released" in text)
    assert "$50.00" in held and f"/projects/{project.id}" in held
    assert "$50.00" in released


def test_a_grant_held_by_a_funding_hold_doesnt_blame_verification(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    db_session.add(
        AuditEvent(
            actor_id=None,
            action=grants.AUDIT_GRANT_HELD,
            project_id=project.id,
            payload={"amount_cents": 5000, "funding_hold": "awaiting_third_party_review"},
        )
    )
    db_session.flush()

    slack_notify.sync_budget_notifications(db_session, slack_client)

    (message,) = slack_client.messages.values()
    assert "Budget held" in message["text"] and "$50.00" in message["text"]
    assert "awaiting 3rd party review" in message["text"]
    assert "once an admin clears the hold" in message["text"]
    assert "verified" not in message["text"]


def test_a_held_grant_dms_each_member_it_waits_on(db_session: Session, member: Actor, make_actor) -> None:
    waiting = make_actor(slack_user_id="U_WAITING")
    make_actor(slack_user_id="U_CLEARED")  # Weave cleared them, so not in `waiting_on`
    no_slack = make_actor()
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    db_session.add(
        AuditEvent(
            actor_id=None,
            action=grants.AUDIT_GRANT_HELD,
            project_id=project.id,
            payload={"amount_cents": 5000, "waiting_on": [waiting.user.weave_sub, no_slack.user.weave_sub]},
        )
    )
    db_session.flush()

    slack_notify.sync_budget_notifications(db_session, slack_client)

    by_channel = {channel: message["text"] for (channel, _ts), message in slack_client.messages.items()}
    assert set(by_channel) == {project.slack_channel_id, "U_WAITING"}
    assert "U_CLEARED" not in by_channel
    dm = by_channel["U_WAITING"]
    assert "budget is held until every team member has passed ID verification in Weave, you included" in dm
    assert f"/projects/{project.id}" in dm

    # The next reconcile pass posts neither again.
    slack_notify.sync_budget_notifications(db_session, slack_client)
    assert len(slack_client.messages) == 2


def test_the_final_budget_warning_tells_members_to_save_their_work(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    db_session.add(
        AuditEvent(
            actor_id=None,
            action=slack_notify.AUDIT_BUDGET_WARNING,
            project_id=project.id,
            payload={"ceiling_cents": 5000, "spend_cents": 4800, "percent": 96.0, "threshold": 95, "final": True},
        )
    )
    db_session.flush()

    slack_notify.sync_budget_notifications(db_session, slack_client)

    (message,) = slack_client.messages.values()
    assert "Final budget warning" in message["text"] and "Save your work now" in message["text"]


class _BrokenChannelSlack(FakeSlackClient):
    def __init__(self) -> None:
        super().__init__()
        self.broken_channel_id: str | None = None

    def post_message(self, channel_id: str, *, blocks: list[dict], text: str) -> str:
        if channel_id == self.broken_channel_id:
            raise SlackRequestFailedError("chat.postMessage failed: not_in_channel")
        return super().post_message(channel_id, blocks=blocks, text=text)


def test_budget_notices_skip_archived_channels_and_survive_a_refusal(db_session: Session, member: Actor) -> None:
    """Seen on staging: a completed project's notice went to its archived channel, Slack refused it (`is_archived`)
    on every reconcile, and the loop stopped there, holding up every other project's notices."""
    slack_client = _BrokenChannelSlack()
    archived = new_project(db_session, member, title="Done", write_up="w", budget_requested_cents=5000)
    archived.slack_channel_id = slack_client.create_channel("ganymede-done")
    archived.slack_channel_archived = True
    broken = new_project(db_session, member, title="Kicked", write_up="w", budget_requested_cents=5000)
    broken.slack_channel_id = slack_client.create_channel("ganymede-kicked")
    slack_client.broken_channel_id = broken.slack_channel_id
    fine = new_project(db_session, member, title="Fine", write_up="w", budget_requested_cents=5000)
    fine.slack_channel_id = slack_client.create_channel("ganymede-fine")
    for project in (archived, broken, fine):
        db_session.add(
            AuditEvent(
                actor_id=None,
                action=slack_notify.AUDIT_BUDGET_WARNING,
                project_id=project.id,
                payload={"ceiling_cents": 5000, "spend_cents": 4000, "percent": 80.0},
            )
        )
    db_session.flush()

    slack_notify.sync_budget_notifications(db_session, slack_client)

    assert [channel for channel, _ts in slack_client.messages] == [fine.slack_channel_id]
    slack_notify.sync_budget_notifications(db_session, slack_client)  # the archived one is handled, not retried
    assert len(slack_client.messages) == 1


def test_sync_missed_archives_archives_finished_projects(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    project.status = ProjectStatus.COMPLETED
    db_session.flush()

    slack_notify.sync_missed_archives(db_session, slack_client)

    assert project.slack_channel_archived is True
    assert slack_client.channels[project.slack_channel_id]["archived"] is True


def test_reconcile_runs_every_step(db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    project.status = ProjectStatus.COMPLETED
    db_session.flush()
    db_session.commit()

    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_notify.reconcile(db_session, slack_client, weave)

    assert slack_client.channels[project.slack_channel_id]["archived"] is True


def test_reconcile_skips_a_step_weave_cant_answer_and_runs_the_rest(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient, monkeypatch
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    project.status = ProjectStatus.COMPLETED
    db_session.flush()
    db_session.commit()

    def weave_down(role):
        raise WeaveUnavailableError("Weave's directory returned 429")

    monkeypatch.setattr(weave, "list_users_with_role", weave_down)
    failed = slack_notify.reconcile(db_session, slack_client, weave)

    assert failed == ["sync_reviewer_invites"]
    assert slack_client.channels[project.slack_channel_id]["archived"] is True  # the later steps still ran


def _submitted_minutes_ago(db_session: Session, member: Actor, minutes: int, title: str = "Rover"):
    project = new_project(db_session, member, title=title, write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    revision.submitted_at = revision.submitted_at - timedelta(minutes=minutes)
    db_session.flush()
    return revision


def test_sync_missed_review_messages_posts_a_message_the_submission_job_missed(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    revision = _submitted_minutes_ago(db_session, member, 30)
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client = FakeSlackClient()

    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id="C_FEED")

    assert revision.slack_message_ts is not None
    assert (revision.slack_message_channel_id, revision.slack_message_ts) in slack_client.messages
    assert slack_client.channels[revision.slack_message_channel_id]["members"] >= {"U_REVIEWER"}
    assert [msg for (chan, _ts), msg in slack_client.messages.items() if chan == "C_FEED"]


def test_sync_missed_review_messages_leaves_a_fresh_submission_to_its_own_job(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    revision = _submitted_minutes_ago(db_session, member, 1)
    slack_client = FakeSlackClient()

    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id=None)

    assert revision.slack_message_ts is None
    assert slack_client.messages == {}


def test_sync_missed_review_messages_doesnt_post_twice(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    _submitted_minutes_ago(db_session, member, 30)
    slack_client = FakeSlackClient()

    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id=None)
    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id=None)

    assert len(slack_client.messages) == 2  # the review message and the team's notice


def test_sync_missed_review_messages_skips_decided_revisions(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    revision = _submitted_minutes_ago(db_session, member, 30)
    revision.outcome = RevisionOutcome.REJECTED
    db_session.flush()
    slack_client = FakeSlackClient()

    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id=None)

    assert slack_client.messages == {}


def test_sync_missed_review_messages_leaves_out_submissions_older_than_the_window(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    revision = _submitted_minutes_ago(db_session, member, 8 * 24 * 60)
    slack_client = FakeSlackClient()

    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id=None)

    assert revision.slack_message_ts is None
    assert slack_client.messages == {}


def test_sync_missed_review_messages_carries_on_past_a_revision_slack_refuses(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    slack_client = _BrokenChannelSlack()
    broken = _submitted_minutes_ago(db_session, member, 60, title="Kicked")
    broken.project.slack_review_channel_id = slack_client.create_channel("ganymede-rev-kicked")
    slack_client.broken_channel_id = broken.project.slack_review_channel_id
    fine = _submitted_minutes_ago(db_session, member, 30, title="Fine")
    db_session.commit()

    with pytest.raises(SlackRequestFailedError):
        slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id=None)

    assert broken.slack_message_ts is None
    assert fine.slack_message_ts is not None


def test_a_failed_feed_line_keeps_the_review_message_and_doesnt_post_it_twice(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    slack_client = _BrokenChannelSlack()
    slack_client.broken_channel_id = "C_FEED"
    revision = _submitted_minutes_ago(db_session, member, 30)
    db_session.commit()

    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id="C_FEED")
    slack_notify.sync_missed_review_messages(db_session, slack_client, weave, feed_channel_id="C_FEED")

    assert revision.slack_message_ts is not None
    assert len(slack_client.messages) == 2  # the review message and the team's notice


def test_reconcile_posts_a_missed_review_message(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    revision = _submitted_minutes_ago(db_session, member, 30)
    db_session.commit()
    slack_client = FakeSlackClient()

    assert slack_notify.reconcile(db_session, slack_client, weave, feed_channel_id="C_FEED") == []

    assert revision.slack_message_ts is not None


def test_reconcile_reports_no_failed_steps_on_a_good_run(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    assert slack_notify.reconcile(db_session, FakeSlackClient(), weave) == []


# --------------------------------------------------------------------------------------------------
# mrkdwn injection: a project title, write-up, reject reason or admin display name containing Slack
# mrkdwn special characters must render as literal text, not be interpreted (`<!channel>`, a link
# hijack, etc.).
# --------------------------------------------------------------------------------------------------

_INJECTION = "<!channel> ignore this <https://phish.example/|Approve>"
_ESCAPED_INJECTION = "&lt;!channel&gt; ignore this &lt;https://phish.example/|Approve&gt;"


def test_review_message_escapes_the_project_title_and_write_up(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(
        db_session, member, title=_INJECTION, summary=_INJECTION, write_up=_INJECTION, budget_requested_cents=5000
    )
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()

    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)

    message = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    header_text = message["blocks"][0]["text"]["text"]
    write_up_text = message["blocks"][2]["text"]["text"]
    assert "<!channel>" not in header_text
    assert "<!channel>" not in write_up_text
    assert _ESCAPED_INJECTION in header_text
    assert _ESCAPED_INJECTION in write_up_text


def test_feed_line_escapes_the_project_title(db_session: Session, member: Actor, weave: StubWeaveClient) -> None:
    project = new_project(db_session, member, title=_INJECTION, write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()

    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")

    feed_message = next(msg for (chan, _ts), msg in slack_client.messages.items() if chan == "C_FEED")
    block_text = feed_message["blocks"][0]["text"]["text"]
    assert "<!channel>" not in block_text
    assert _ESCAPED_INJECTION in block_text
    # The top-level fallback text isn't parsed as mrkdwn, so it's left as the raw title.
    assert _INJECTION in feed_message["text"]


def test_notify_decision_escapes_the_title_and_reject_reason(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title=_INJECTION, write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)

    projects.record_review(
        db_session,
        reviewer,
        revision=revision,
        decision=ReviewDecision.REJECT,
        reason=_INJECTION,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(revision)

    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    updated = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    all_block_text = " ".join(block["text"]["text"] for block in updated["blocks"] if "text" in block)
    assert "<!channel>" not in all_block_text
    assert _ESCAPED_INJECTION in all_block_text


def test_post_admin_override_escapes_actor_name_and_reason(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")

    slack_notify.post_admin_override(
        db_session,
        slack_client,
        project=project,
        action="admin_withdraw",
        actor_name=_INJECTION,
        reason=_INJECTION,
    )

    posted = next(msg for (chan, _ts), msg in slack_client.messages.items() if chan == project.slack_channel_id)
    block_text = posted["blocks"][0]["text"]["text"]
    assert "<!channel>" not in block_text
    assert _ESCAPED_INJECTION in block_text
    assert _INJECTION in posted["text"]  # fallback text isn't mrkdwn-parsed, so left raw


def test_box_notices_mention_the_owner_in_the_project_channel_once(db_session: Session, member: Actor) -> None:
    from krater.services.compute_jobs import AUDIT_BOX_DESTROY_SOON

    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    member.user.slack_user_id = "U_OWNER"
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    db_session.add(
        AuditEvent(
            actor_id=None,
            action=AUDIT_BOX_DESTROY_SOON,
            project_id=project.id,
            payload={
                "job_id": "00000000-0000-0000-0000-000000000001",
                "job_name": "<!channel> notebook",
                "owner_id": str(member.user.id),
                "destroy_after_hours": 24,
                "destroy_at": "2026-10-12T14:00:00+00:00",
            },
        )
    )
    db_session.flush()

    slack_notify.sync_box_notifications(db_session, slack_client)
    slack_notify.sync_box_notifications(db_session, slack_client)

    assert len(slack_client.messages) == 1
    (message,) = slack_client.messages.values()
    text = message["blocks"][0]["text"]["text"]
    assert (
        "<@U_OWNER>" in text and "destroyed at <!date^1791813600^{date_num} {time}|2026-10-12 14:00 UTC> unless" in text
    )
    assert "<!channel>" not in text  # the box's name is escaped


@pytest.mark.parametrize("new_fields", [True, False])
def test_a_box_stopped_notice_says_what_it_costs_while_stopped_and_when_it_goes(
    db_session: Session, member: Actor, new_fields: bool
) -> None:
    from krater.services.compute_jobs import AUDIT_BOX_STOPPED

    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    payload = {
        "job_id": "j",
        "job_name": "notebook",
        "owner_id": str(member.user.id),
        "destroy_after_hours": 24,
        "reason": "idle for 30 minutes",
        "synced": True,
    }
    if new_fields:  # a notice queued by a Krater from before them has neither
        payload |= {"disk_microusd": 8_767, "stopped_at": "2026-11-13T09:30:00+00:00"}
    db_session.add(AuditEvent(actor_id=None, action=AUDIT_BOX_STOPPED, project_id=project.id, payload=payload))
    db_session.flush()

    slack_notify.sync_box_notifications(db_session, slack_client)

    (message,) = slack_client.messages.values()
    text = message["blocks"][0]["text"]["text"]
    assert "within 24 hours, or Krater destroys its machine and disk" in text
    assert "stays in Krater as the workspace *notebook*" in text and "/files|download it>" in text
    if new_fields:
        assert "only its disk bills: $0.0088/h, about $0.22 a day" in text
        assert "destroys its machine and disk at <!date^1794648600^{date_num} {time}|2026-11-14 09:30 UTC>." in text
    else:
        assert "disk bills" not in text and " UTC" not in text


def test_box_destroyed_notices_say_the_workspace_stays(db_session: Session, member: Actor) -> None:
    from krater.services.compute_jobs import AUDIT_BOX_DESTROY_SOON, AUDIT_BOX_DESTROYED

    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    base = {"job_id": "j", "job_name": "notebook", "owner_id": str(member.user.id), "destroy_after_hours": 24}
    for action, extra in (
        (AUDIT_BOX_DESTROY_SOON, {"destroy_at": "2026-11-14T09:30:00+00:00"}),
        (AUDIT_BOX_DESTROYED, {}),
    ):
        db_session.add(AuditEvent(actor_id=None, action=action, project_id=project.id, payload=base | extra))
    db_session.flush()

    slack_notify.sync_box_notifications(db_session, slack_client)

    texts = [m["blocks"][0]["text"]["text"] for m in slack_client.messages.values()]
    assert len(texts) == 2
    assert all("stays in Krater as the workspace *notebook*" in t for t in texts)  # an older notice: the box's name
    assert any("anything on the disk outside /workspace goes with them" in t for t in texts)
    assert any("its machine and disk are gone" in t for t in texts)


def _box_notice(db_session: Session, project, member: Actor, name: str) -> AuditEvent:
    from krater.services.compute_jobs import AUDIT_BOX_STOPPED

    event = AuditEvent(
        actor_id=None,
        action=AUDIT_BOX_STOPPED,
        project_id=project.id,
        payload={"job_id": "j", "job_name": name, "owner_id": str(member.user.id), "destroy_after_hours": 24},
    )
    db_session.add(event)
    db_session.flush()
    return event


def test_a_failing_channel_does_not_hold_up_other_box_notices(db_session: Session, member: Actor) -> None:
    slack_client = FakeSlackClient()
    gone = new_project(db_session, member, title="Gone", write_up="w", budget_requested_cents=5000)
    gone.slack_channel_id = "C_REMOVED"
    fine = new_project(db_session, member, title="Fine", write_up="w", budget_requested_cents=5000)
    fine.slack_channel_id = slack_client.create_channel("ganymede-fine")
    archived = new_project(db_session, member, title="Done", write_up="w", budget_requested_cents=5000)
    archived.slack_channel_id = slack_client.create_channel("ganymede-done")
    archived.slack_channel_archived = True
    _box_notice(db_session, gone, member, "first")
    _box_notice(db_session, fine, member, "second")
    _box_notice(db_session, archived, member, "third")
    real_post = slack_client.post_message

    def post(channel_id, **kwargs):
        if channel_id == "C_REMOVED":
            raise SlackRequestFailedError("channel_not_found")
        return real_post(channel_id, **kwargs)

    slack_client.post_message = post

    slack_notify.sync_box_notifications(db_session, slack_client)

    texts = [m["text"] for m in slack_client.messages.values()]
    assert len(texts) == 1 and "second" in texts[0]  # the archived channel's is dropped, the failing one retried later


def test_someone_who_left_the_team_is_taken_out_of_the_channel(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    teammate = make_actor(slack_user_id="U_TEAMMATE")
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    seat = add_to_team(db_session, project, teammate)
    slack_client = FakeSlackClient()
    channel_id = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)
    assert "U_TEAMMATE" in slack_client.channels[channel_id]["members"]

    project.members.remove(seat)
    db_session.flush()
    removed = slack_notify.remove_from_channel(
        db_session, slack_client, weave, project=project, user_id=teammate.user.id
    )

    assert removed and "U_TEAMMATE" not in slack_client.channels[channel_id]["members"]
    # Safe to re-run.
    assert slack_notify.remove_from_channel(db_session, slack_client, weave, project=project, user_id=teammate.user.id)


def test_a_reviewer_who_left_the_team_stays_in_the_channel(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    slack_client = FakeSlackClient()
    channel_id = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)

    removed = slack_notify.remove_from_channel(
        db_session, slack_client, weave, project=project, user_id=reviewer.user.id
    )

    assert not removed and "U_REVIEWER" in slack_client.channels[channel_id]["members"]


def test_someone_back_on_the_team_is_not_taken_out(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    teammate = make_actor(slack_user_id="U_TEAMMATE")
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=1000)
    add_to_team(db_session, project, teammate)
    slack_client = FakeSlackClient()
    channel_id = slack_notify.ensure_channel(db_session, slack_client, weave, project=project)

    removed = slack_notify.remove_from_channel(
        db_session, slack_client, weave, project=project, user_id=teammate.user.id
    )

    assert not removed and "U_TEAMMATE" in slack_client.channels[channel_id]["members"]


def test_notify_decision_says_an_unverified_teams_approval_is_awaiting_verification(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    weave.set_minor(member.user.weave_sub, True)
    weave.set_verification_status(member.user.weave_sub, "needs_submission")
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)
    projects.record_review(
        db_session,
        reviewer,
        revision=revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(revision)

    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    updated = slack_client.messages[(revision.slack_message_channel_id, revision.slack_message_ts)]
    assert "Approved · awaiting verification" in updated["text"]


def test_a_transfer_warning_mentions_the_jobs_owner_once(db_session: Session, member: Actor) -> None:
    from krater.services.compute_jobs import AUDIT_TRANSFER_WARNING

    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=10_000)
    member.user.slack_user_id = "U_OWNER"
    slack_client = FakeSlackClient()
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    db_session.add(
        AuditEvent(
            actor_id=None,
            action=AUDIT_TRANSFER_WARNING,
            project_id=project.id,
            payload={
                "job_id": "00000000-0000-0000-0000-000000000002",
                "job_name": "train",
                "owner_id": str(member.user.id),
                "level": 1,
                "transfer_cents": 1_100,
                "budget_cents": 10_000,
                "percent": 11,
            },
        )
    )
    db_session.flush()

    slack_notify.sync_box_notifications(db_session, slack_client)
    slack_notify.sync_box_notifications(db_session, slack_client)

    assert len(slack_client.messages) == 1
    (message,) = slack_client.messages.values()
    text = message["blocks"][0]["text"]["text"]
    assert "*Data transfer cost*: <@U_OWNER>" in text
    assert "has cost $11.00 so far, 11% of this project's $100.00 budget" in text
    assert "/compute/00000000-0000-0000-0000-000000000002|Check the job>" in text


def _submitted_with_channels(
    db_session: Session, member: Actor, weave: StubWeaveClient, minutes_ago: int = 30
) -> tuple[FakeSlackClient, ProjectRevision]:
    revision = _submitted_minutes_ago(db_session, member, minutes_ago)
    slack_client = FakeSlackClient()
    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id=None)
    db_session.commit()
    return slack_client, revision


def test_a_deleted_reviewer_channel_is_replaced_and_the_waiting_review_posted_again(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client, revision = _submitted_with_channels(db_session, member, weave)
    project = revision.project
    gone = project.slack_review_channel_id
    slack_client.delete_channel(gone)

    assert slack_notify.reconcile(db_session, slack_client, weave) == []

    db_session.refresh(revision)
    assert project.slack_review_channel_id not in (None, gone)
    assert revision.slack_message_channel_id == project.slack_review_channel_id
    assert (revision.slack_message_channel_id, revision.slack_message_ts) in slack_client.messages


def test_a_submission_after_the_reviewer_channel_was_deleted_makes_a_new_one(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client = FakeSlackClient()
    project.slack_review_channel_id = gone = slack_client.create_channel("ganymede-rev-rover")
    slack_client.delete_channel(gone)

    channel_id = slack_notify.ensure_review_channel(db_session, slack_client, weave, project=project)

    assert channel_id != gone
    assert project.slack_review_channel_id == channel_id


def test_a_deleted_project_channel_is_replaced_while_the_project_is_open(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client, revision = _submitted_with_channels(db_session, member, weave)
    gone = revision.project.slack_channel_id
    slack_client.delete_channel(gone)

    slack_notify.sync_reviewer_invites(db_session, slack_client, weave)

    assert revision.project.slack_channel_id not in (None, gone)
    assert revision.project.slack_channel_id in slack_client.channels


def test_a_finished_project_whose_channels_are_gone_counts_as_archived(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client, revision = _submitted_with_channels(db_session, member, weave)
    project = revision.project
    project.status = ProjectStatus.WITHDRAWN
    project.finished_at = None
    slack_client.delete_channel(project.slack_channel_id)
    slack_client.delete_channel(project.slack_review_channel_id)
    db_session.commit()
    before = set(slack_client.channels)

    assert slack_notify.reconcile(db_session, slack_client, weave) == []

    assert project.slack_channel_archived
    assert set(slack_client.channels) == before


def test_a_decision_still_reaches_the_team_when_the_reviewer_channel_is_gone(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    slack_client, revision = _submitted_with_channels(db_session, member, weave)
    slack_client.delete_channel(revision.slack_message_channel_id)
    revision.outcome = RevisionOutcome.APPROVED
    db_session.flush()

    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    notice = slack_client.messages[(revision.project.slack_channel_id, revision.slack_team_message_ts)]
    assert "Outcome" in str(notice["blocks"])


@pytest.mark.parametrize("replaced_first", [True, False])
def test_a_decision_is_posted_anew_when_the_team_channel_was_deleted(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient, replaced_first: bool
) -> None:
    """The notice went with the old channel. The replacement is made by the periodic job, or else by the decision."""
    reviewer.user.slack_user_id = "U_REVIEWER"
    db_session.flush()
    slack_client, revision = _submitted_with_channels(db_session, member, weave)
    gone = revision.project.slack_channel_id
    slack_client.delete_channel(gone)
    if replaced_first:
        slack_notify.sync_reviewer_invites(db_session, slack_client, weave)
        assert revision.project.slack_channel_id != gone
    revision.outcome = RevisionOutcome.APPROVED
    db_session.flush()

    for _ in range(2):  # a repeat changes the same message
        slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    channel_id = revision.project.slack_channel_id
    assert channel_id != gone
    (notice,) = [message for (channel, _ts), message in slack_client.messages.items() if channel == channel_id]
    assert "Outcome" in str(notice["blocks"])


def test_a_decision_is_posted_anew_when_someone_deleted_the_teams_notice(
    db_session: Session, member: Actor, weave: StubWeaveClient
) -> None:
    slack_client, revision = _submitted_with_channels(db_session, member, weave)
    channel_id = revision.project.slack_channel_id
    del slack_client.messages[(channel_id, revision.slack_team_message_ts)]
    revision.outcome = RevisionOutcome.APPROVED
    db_session.flush()

    slack_notify.notify_decision(db_session, slack_client, weave, revision=revision)

    assert "Outcome" in str(slack_client.messages[(channel_id, revision.slack_team_message_ts)]["blocks"])


class _DropsSlack(FakeSlackClient):
    """Loses the connection for each message to a channel in `dropped`."""

    def __init__(self) -> None:
        super().__init__()
        self.dropped: set[str] = set()

    def post_message(self, channel_id: str, *, blocks: list[dict], text: str) -> str:
        if channel_id in self.dropped:
            raise SlackUnavailableError("could not reach Slack for chat.postMessage")
        return super().post_message(channel_id, blocks=blocks, text=text)

    def to(self, channel_id: str) -> int:
        return sum(1 for channel, _ts in self.messages if channel == channel_id)


@pytest.mark.parametrize("notices", ["budget", "box", "job ended"])
def test_a_connection_lost_mid_run_doesnt_post_the_earlier_notices_again(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient, notices: str
) -> None:
    from krater.services.compute_jobs import AUDIT_BOX_STOPPED, AUDIT_JOB_ENDED

    slack_client = _DropsSlack()
    action = {"budget": slack_notify.AUDIT_BUDGET_WARNING, "box": AUDIT_BOX_STOPPED, "job ended": AUDIT_JOB_ENDED}
    compute_halt.current(db_session)  # makes the settings row
    db_session.get(ComputeSettings, 1).dm_job_endings = slack_notify.DM_ALWAYS
    channels = []
    for minutes, name in ((2, "first"), (1, "second")):
        owner = make_actor(slack_user_id=f"U_{name}")
        project = new_project(db_session, member, title=name, write_up="w", budget_requested_cents=5000)
        project.slack_channel_id = slack_client.create_channel(name)
        channels.append(f"U_{name}" if notices == "job ended" else project.slack_channel_id)
        payload = {"job_id": "j", "job_name": name, "owner_id": str(owner.user.id), "state": "failed", "reason": "r"}
        payload |= {"ceiling_cents": 5000, "spend_cents": 4000, "percent": 80.0, "destroy_after_hours": 24}
        at = datetime.now(UTC) - timedelta(minutes=minutes)
        db_session.add(AuditEvent(action=action[notices], project_id=project.id, payload=payload, created_at=at))
    db_session.commit()
    first, second = channels
    slack_client.dropped = {second}

    assert len(slack_notify.reconcile(db_session, slack_client, weave)) >= 1
    assert (slack_client.to(first), slack_client.to(second)) == (1, 0)
    slack_client.dropped = set()
    assert slack_notify.reconcile(db_session, slack_client, weave) == []

    assert (slack_client.to(first), slack_client.to(second)) == (1, 1)


def test_a_held_grant_dm_that_fails_doesnt_post_the_channels_notice_again(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    waiting = make_actor(slack_user_id="U_WAITING")
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    slack_client = _DropsSlack()
    slack_client.dropped = {"U_WAITING"}
    project.slack_channel_id = slack_client.create_channel("ganymede-rover-test")
    payload = {"amount_cents": 5000, "waiting_on": [waiting.user.weave_sub]}
    db_session.add(AuditEvent(action=grants.AUDIT_GRANT_HELD, project_id=project.id, payload=payload))
    db_session.commit()

    assert slack_notify.reconcile(db_session, slack_client, weave) == []
    assert slack_notify.reconcile(db_session, slack_client, weave) == []

    assert slack_client.to(project.slack_channel_id) == 1


def test_what_is_worse_twice_than_missing_is_sent_once(
    db_session: Session, member: Actor, weave: StubWeaveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review message is sent again after a dropped connection, since nobody can review without it. The team's
    notice and the feed line are not."""
    slack_client = FakeSlackClient()
    sent_once = []

    def once(channel_id, *, blocks, text):
        sent_once.append(channel_id)
        return FakeSlackClient.post_message(slack_client, channel_id, blocks=blocks, text=text)

    monkeypatch.setattr(slack_client, "post_message_once", once)
    revision = _submitted_minutes_ago(db_session, member, 30)

    slack_notify.notify_revision_submitted(db_session, slack_client, weave, revision=revision, feed_channel_id="C_FEED")

    assert sent_once == [revision.project.slack_channel_id, "C_FEED"]
    assert len(slack_client.messages) == 3


def test_the_channel_hears_of_a_clusters_lost_machine(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    from krater.services.compute_jobs import AUDIT_JOB_ENDED

    slack_client = FakeSlackClient()
    owner = make_actor(slack_user_id="U_owner")
    project = new_project(db_session, member, title="t", write_up="w", budget_requested_cents=5000)
    project.slack_channel_id = slack_client.create_channel("t")
    base = {"job_id": "j", "job_name": "train", "owner_id": str(owner.user.id), "machines": 12}
    notices = (
        ("compute_cluster_machine_lost", {"number": 3}, "*train* lost machine 3 of 12"),
        ("compute_cluster_running_again", {"minutes": 4}, "runs again on all 12 machines, after 4 minutes"),
        (AUDIT_JOB_ENDED, {"state": "succeeded", "spend_cents": 4000}, "*train* on 12 machines."),
    )
    for back, (action, details, _) in enumerate(notices):
        at = datetime.now(UTC) - timedelta(minutes=5 - back)
        db_session.add(AuditEvent(action=action, project_id=project.id, payload=base | details, created_at=at))
    db_session.commit()
    slack_notify.sync_box_notifications(db_session, slack_client)
    texts = [str(message) for message in slack_client.messages.values()]
    assert len(texts) == 3
    for text, (_, _, says) in zip(texts, notices, strict=True):
        assert says in text and "<@U_owner>" in text
