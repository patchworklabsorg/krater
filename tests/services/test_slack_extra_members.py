"""`KRATER_SLACK_EXTRA_MEMBER_IDS`: accounts in every project channel that are neither reviewers nor on a team."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.services import projects, slack_notify
from krater.services.actor import GROUP_MEMBER, Actor
from krater.slack.errors import SlackRequestFailedError
from krater.slack.fake import FakeSlackClient
from krater.weave import StubWeaveClient
from tests.factories import new_project
from tests.services.conftest import add_to_team

BOT, SHARED = "U0EXTRABOT", "U0SHARED1"


@pytest.fixture(autouse=True)
def _extras(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "slack_extra_member_ids", [BOT, SHARED])


def _submitted(db_session: Session, member: Actor):
    member.user.slack_user_id = "U_MEMBER"
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    return projects.submit(db_session, member, project=project, criteria_read=True)


def _notify(db_session: Session, slack: FakeSlackClient, weave: StubWeaveClient, project) -> None:
    slack_notify.notify_revision_submitted(
        db_session, slack, weave, revision=project.current_revision, feed_channel_id=None
    )


def _members(slack: FakeSlackClient, project) -> tuple[set[str], set[str]]:
    return (
        slack.channels[project.slack_channel_id]["members"],
        slack.channels[project.slack_review_channel_id]["members"],
    )


def test_new_channels_of_both_kinds_get_them(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    project = _submitted(db_session, member)
    slack = FakeSlackClient()

    _notify(db_session, slack, weave, project)

    assert _members(slack, project) == ({"U_MEMBER", "U_REVIEWER", BOT, SHARED}, {"U_REVIEWER", BOT, SHARED})


def test_the_reconcile_adds_them_to_open_channels_even_with_no_reviewers(
    db_session: Session, member: Actor, weave: StubWeaveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _submitted(db_session, member)
    slack = FakeSlackClient()
    with monkeypatch.context() as before:
        before.setattr(get_settings(), "slack_extra_member_ids", [])
        _notify(db_session, slack, weave, project)
    assert _members(slack, project) == ({"U_MEMBER"}, set())

    slack_notify.sync_reviewer_invites(db_session, slack, weave)

    assert _members(slack, project) == ({"U_MEMBER", BOT, SHARED}, {BOT, SHARED})


def test_one_on_the_team_stays_out_of_the_reviewer_channel(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _submitted(db_session, member)
    shared = make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id=SHARED)
    slack = FakeSlackClient()
    _notify(db_session, slack, weave, project)
    assert SHARED in _members(slack, project)[1]

    add_to_team(db_session, project, shared, accepted=False)
    slack_notify.sync_reviewer_invites(db_session, slack, weave)
    assert _members(slack, project)[1] == {BOT}  # taken out, not only left uninvited

    invited: list[str] = []
    monkeypatch.setattr(slack, "invite_users", lambda channel_id, ids: invited.extend(ids))
    slack_notify.sync_review_channel(db_session, slack, weave, project=project)
    assert invited == [BOT]  # never in, not even until the next line takes them out


def test_one_who_is_also_a_reviewer_follows_the_same_rule(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = SHARED
    project = _submitted(db_session, member)
    add_to_team(db_session, project, reviewer)
    slack = FakeSlackClient()

    _notify(db_session, slack, weave, project)

    assert _members(slack, project) == ({"U_MEMBER", BOT, SHARED}, {BOT})


def test_leaving_the_team_doesnt_take_one_out_of_the_channel(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient
) -> None:
    project = _submitted(db_session, member)
    shared = make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id=SHARED)
    slack = FakeSlackClient()
    _notify(db_session, slack, weave, project)

    removed = slack_notify.remove_from_channel(db_session, slack, weave, project=project, user_id=shared.user.id)

    assert not removed
    assert SHARED in _members(slack, project)[0]


class _RefusesTheBot(FakeSlackClient):
    """Fails any invite that names the bot, with an error the live client doesn't skip."""

    def invite_users(self, channel_id: str, slack_user_ids: list[str]) -> None:
        if BOT in slack_user_ids:
            raise SlackRequestFailedError("conversations.invite failed: no_permission", code="no_permission")
        super().invite_users(channel_id, slack_user_ids)


def test_one_slack_refuses_stops_neither_the_others_nor_the_review_message(
    db_session: Session, member: Actor, reviewer: Actor, make_actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"
    project = _submitted(db_session, member)
    slack = _RefusesTheBot()

    _notify(db_session, slack, weave, project)

    assert project.current_revision.slack_message_ts is not None
    assert _members(slack, project) == ({"U_MEMBER", "U_REVIEWER"}, {"U_REVIEWER"})

    make_actor(groups=reviewer.groups, slack_user_id="U_NEW")
    slack_notify.sync_reviewer_invites(db_session, slack, weave)
    assert all("U_NEW" in members for members in _members(slack, project))


def test_a_rate_limited_invite_isnt_sent_again_at_once(
    db_session: Session, member: Actor, weave: StubWeaveClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _submitted(db_session, member)
    slack = FakeSlackClient()
    _notify(db_session, slack, weave, project)
    calls = []

    def limited(channel_id: str, slack_user_ids: list[str]) -> None:
        calls.append(slack_user_ids)
        raise SlackRequestFailedError("conversations.invite failed: ratelimited", code="ratelimited")

    monkeypatch.setattr(slack, "invite_users", limited)
    with pytest.raises(SlackRequestFailedError, match="ratelimited"):
        slack_notify.ensure_channel(db_session, slack, weave, project=project)
    assert len(calls) == 1


class _WontRemove(FakeSlackClient):
    """Refuses to take `stuck` out of a channel, as a workspace that limits who may remove people."""

    def __init__(self, stuck: str, code: str = "restricted_action", *, refused: bool = True) -> None:
        super().__init__()
        self.stuck = stuck
        self.error = SlackRequestFailedError(f"conversations.kick failed: {code}", code=code, refused=refused)

    def remove_user(self, channel_id: str, slack_user_id: str) -> None:
        if slack_user_id == self.stuck:
            raise self.error
        super().remove_user(channel_id, slack_user_id)


def test_one_slack_wont_take_out_holds_up_neither_the_review_message_nor_other_removals(
    db_session: Session, member: Actor, reviewer: Actor, make_actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_REVIEWER"  # sorts after SHARED
    project = _submitted(db_session, member)
    slack = _WontRemove(SHARED)
    add_to_team(db_session, project, make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id=SHARED))

    _notify(db_session, slack, weave, project)

    assert project.current_revision.slack_message_ts is not None
    assert _members(slack, project)[1] == {"U_REVIEWER", BOT}

    add_to_team(db_session, project, reviewer, accepted=False)
    slack_notify.sync_review_channel(db_session, slack, weave, project=project)
    assert _members(slack, project)[1] == {BOT}


@pytest.mark.parametrize(("code", "refused"), [("ratelimited", True), ("internal_error", False)])
def test_a_removal_that_may_work_later_holds_the_review_message(
    db_session: Session, member: Actor, make_actor, weave: StubWeaveClient, code: str, refused: bool
) -> None:
    project = _submitted(db_session, member)
    add_to_team(db_session, project, make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id=SHARED))

    with pytest.raises(SlackRequestFailedError, match=code):
        _notify(db_session, _WontRemove(SHARED, code, refused=refused), weave, project)
    assert project.current_revision.slack_message_ts is None


def test_a_reviewer_slack_wont_take_out_stops_the_review_message_but_not_other_removals(
    db_session: Session, member: Actor, reviewer: Actor, make_actor, weave: StubWeaveClient
) -> None:
    reviewer.user.slack_user_id = "U_A"
    make_actor(groups=reviewer.groups, slack_user_id="U_OTHER")
    other = make_actor(groups=reviewer.groups, slack_user_id="U_Z")  # taken out after U_A
    project = _submitted(db_session, member)
    slack = _WontRemove("U_A")
    _notify(db_session, slack, weave, project)
    project.current_revision.slack_message_ts = None
    add_to_team(db_session, project, reviewer)
    add_to_team(db_session, project, other)

    with pytest.raises(SlackRequestFailedError, match="restricted_action"):
        _notify(db_session, slack, weave, project)
    assert project.current_revision.slack_message_ts is None
    assert _members(slack, project)[1] == {"U_A", "U_OTHER", BOT, SHARED}
