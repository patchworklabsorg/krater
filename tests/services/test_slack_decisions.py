"""Telling a project's channels its decision (`slack_notify.notify_decision`), and catching the ones that were missed
(`slack_notify.sync_missed_decisions`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from krater.models import FundingHold, ProjectRevision, ProjectStatus, ReviewDecision, ReviewSource, RevisionOutcome
from krater.services import projects, slack_notify
from krater.services.actor import Actor
from krater.slack.errors import SlackError, SlackRequestFailedError, SlackUnavailableError
from krater.slack.fake import FakeSlackClient
from krater.weave import StubWeaveClient
from tests.factories import new_project


class FlakySlack(FakeSlackClient):
    """Fails posts to the channels in `no_posts`, and edits in those in `no_edits`, with the error given for each."""

    def __init__(self) -> None:
        super().__init__()
        self.no_posts: dict[str, SlackError] = {}
        self.no_edits: dict[str, SlackError] = {}

    def post_message(self, channel_id: str, *, blocks: list[dict], text: str) -> str:
        if channel_id in self.no_posts:
            raise self.no_posts[channel_id]
        return super().post_message(channel_id, blocks=blocks, text=text)

    def update_message(self, channel_id: str, ts: str, *, blocks: list[dict], text: str) -> None:
        if channel_id in self.no_edits:
            raise self.no_edits[channel_id]
        super().update_message(channel_id, ts, blocks=blocks, text=text)

    def decisions(self, channel_id: str) -> list[str]:
        """The decisions posted in a channel as messages of their own."""
        return [m["text"] for (c, _ts), m in self.messages.items() if c == channel_id and m["text"].startswith("The ")]


DOWN = SlackUnavailableError("could not reach Slack")
REFUSED = SlackRequestFailedError("chat.postMessage failed: is_archived", code="is_archived", refused=True)


@pytest.fixture
def slack() -> FlakySlack:
    return FlakySlack()


@pytest.fixture
def revision(
    db_session: Session, member: Actor, reviewer: Actor, weave: StubWeaveClient, slack: FlakySlack
) -> ProjectRevision:
    """A proposal for $50.00 in review, with its messages in Slack."""
    member.user.slack_user_id, reviewer.user.slack_user_id = "U_LEAD", "U_REVIEWER"
    project = new_project(db_session, member, title="Rover", write_up="w", budget_requested_cents=5000)
    project = projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision
    slack_notify.notify_revision_submitted(db_session, slack, weave, revision=revision, feed_channel_id=None)
    db_session.commit()
    return revision


def _decide(db_session, reviewer, weave, revision, decision=ReviewDecision.APPROVE, **kwargs) -> None:
    projects.record_review(
        db_session,
        reviewer,
        revision=revision,
        decision=decision,
        source=ReviewSource.WEB,
        weave_client=weave,
        **kwargs,
    )
    db_session.commit()


def _channels(revision: ProjectRevision) -> tuple[str, str]:
    return revision.project.slack_review_channel_id, revision.project.slack_channel_id


def _sweep(db_session, slack, weave, *, after: timedelta = timedelta(minutes=30)) -> None:
    slack_notify.sync_missed_decisions(db_session, slack, weave, now=datetime.now(UTC) + after)


def test_an_approval_is_a_new_message_in_both_channels_once(db_session, reviewer, weave, slack, revision) -> None:
    _decide(db_session, reviewer, weave, revision)

    for _ in range(2):
        slack_notify.notify_decision(db_session, slack, weave, revision=revision)
    _sweep(db_session, slack, weave)

    for channel_id in _channels(revision):
        assert slack.decisions(channel_id) == ["The proposal for Rover is approved for $50.00."]


def test_another_amount_is_said_once_with_its_reason(db_session, reviewer, weave, slack, revision) -> None:
    _decide(db_session, reviewer, weave, revision, budget_cents=70000, reason="Covers the full plan.")

    slack_notify.notify_decision(db_session, slack, weave, revision=revision)

    _, team = _channels(revision)
    assert slack.decisions(team) == [
        "The proposal for Rover is approved. Approved for $700.00, more than the $50.00 asked for."
    ]
    assert "Covers the full plan." in str(list(slack.messages.values())[-1]["blocks"])


def test_a_held_approval_says_what_it_waits_on(db_session, reviewer, weave, slack, revision) -> None:
    _decide(db_session, reviewer, weave, revision, funding_hold=FundingHold.AWAITING_THIRD_PARTY_REVIEW)

    slack_notify.notify_decision(db_session, slack, weave, revision=revision)

    _, team = _channels(revision)
    assert slack.decisions(team) == ["The proposal for Rover is approved for $50.00 (awaiting 3rd party review)."]


@pytest.mark.parametrize("error", [DOWN, REFUSED])
def test_an_edit_that_fails_keeps_no_channel_from_being_told(
    db_session, reviewer, weave, slack, revision, error
) -> None:
    _decide(db_session, reviewer, weave, revision)
    review, team = _channels(revision)
    slack.no_edits[review] = error

    with pytest.raises(SlackError):  # so the job tries the edit again
        slack_notify.notify_decision(db_session, slack, weave, revision=revision)
    assert len(slack.decisions(review)) == len(slack.decisions(team)) == 1

    slack.no_edits.clear()
    slack_notify.notify_decision(db_session, slack, weave, revision=revision)
    assert "Outcome" in str(slack.messages[(review, revision.slack_message_ts)]["blocks"])
    assert len(slack.decisions(review)) == len(slack.decisions(team)) == 1


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("error", [DOWN, REFUSED])
def test_a_channel_that_fails_is_told_later_and_the_other_only_once(
    db_session, reviewer, weave, slack, revision, which: int, error
) -> None:
    _decide(db_session, reviewer, weave, revision)
    failing, other = _channels(revision)[which], _channels(revision)[1 - which]
    slack.no_posts[failing] = error

    with pytest.raises(SlackError):
        slack_notify.notify_decision(db_session, slack, weave, revision=revision)
    assert (len(slack.decisions(failing)), len(slack.decisions(other))) == (0, 1)

    slack.no_posts.clear()
    _sweep(db_session, slack, weave)
    assert (len(slack.decisions(failing)), len(slack.decisions(other))) == (1, 1)


@pytest.mark.parametrize("decision", [ReviewDecision.APPROVE, ReviewDecision.REJECT])
@pytest.mark.parametrize("override", [False, True])
def test_a_decision_whose_job_was_lost_is_posted_by_the_reconcile(
    db_session, reviewer, admin, weave, slack, revision, decision, override: bool
) -> None:
    if override:
        projects.admin_decide(
            db_session, admin, revision=revision, decision=decision, reason="Because.", weave_client=weave
        )
        db_session.commit()
    else:
        _decide(db_session, reviewer, weave, revision, decision, reason="Because.")

    _sweep(db_session, slack, weave, after=timedelta(minutes=5))  # its own job may still be at it
    assert not any(slack.decisions(channel) for channel in _channels(revision))

    for _ in range(2):
        _sweep(db_session, slack, weave)
    assert [len(slack.decisions(channel)) for channel in _channels(revision)] == [1, 1]


def test_the_reconcile_leaves_old_undated_and_withdrawn_decisions_alone(
    db_session, reviewer, weave, slack, revision
) -> None:
    _decide(db_session, reviewer, weave, revision)
    before = len(slack.messages)

    _sweep(db_session, slack, weave, after=timedelta(days=8))
    decided_at, revision.decided_at = revision.decided_at, None  # from before Krater kept when
    db_session.commit()
    _sweep(db_session, slack, weave)
    revision.decided_at, revision.project.status = decided_at, ProjectStatus.WITHDRAWN
    db_session.commit()
    _sweep(db_session, slack, weave)

    assert len(slack.messages) == before


def test_a_decision_finds_its_channels_when_krater_never_recorded_the_submission(
    db_session, reviewer, weave, slack, revision
) -> None:
    """The submission's job failed after it made the channels, and rolled back what it knew of them."""
    project = revision.project
    project.slack_channel_id = project.slack_review_channel_id = None
    revision.slack_message_channel_id = revision.slack_message_ts = revision.slack_team_message_ts = None
    db_session.commit()
    _decide(db_session, reviewer, weave, revision)

    slack_notify.notify_decision(db_session, slack, weave, revision=revision)

    assert None not in _channels(revision)
    assert [len(slack.decisions(channel)) for channel in _channels(revision)] == [1, 1]


def test_a_refused_channel_holds_up_nobody_and_raises_no_alert(db_session, reviewer, weave, slack, revision) -> None:
    _decide(db_session, reviewer, weave, revision)
    review, team = _channels(revision)
    slack.no_posts[review] = REFUSED

    assert slack_notify.reconcile(db_session, slack, weave) == []  # too soon: nothing tried
    _sweep(db_session, slack, weave)  # doesn't raise
    assert len(slack.decisions(team)) == 1

    slack.no_posts[review] = DOWN
    with pytest.raises(SlackUnavailableError):
        _sweep(db_session, slack, weave)


def test_an_archived_channel_and_a_pending_revision_are_told_nothing(
    db_session, reviewer, weave, slack, revision
) -> None:
    before = len(slack.messages)
    slack_notify.notify_decision(db_session, slack, weave, revision=revision)
    assert revision.outcome is RevisionOutcome.PENDING and revision.slack_team_decision_at is None

    revision.project.slack_channel_archived = revision.project.slack_review_channel_archived = True
    db_session.commit()
    _decide(db_session, reviewer, weave, revision)
    slack_notify.notify_decision(db_session, slack, weave, revision=revision)

    assert len(slack.messages) == before
    assert revision.slack_team_decision_at and revision.slack_review_decision_at  # so nothing tries again
