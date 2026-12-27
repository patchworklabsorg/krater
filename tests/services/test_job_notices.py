"""Notices about jobs that belong together share a message (`krater.services.job_notices`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from krater.compute.clusters import AUDIT_BACK, AUDIT_LOST
from krater.models import AuditEvent, SlackNotification
from krater.services import job_notices, slack_notify
from krater.services.compute_jobs import (
    AUDIT_CHECKPOINT_OVERDUE,
    AUDIT_JOB_ENDED,
    AUDIT_JOB_IDLE,
    AUDIT_TRANSFER_WARNING,
)
from krater.slack.errors import SlackRequestFailedError, SlackUnavailableError
from krater.slack.fake import FakeSlackClient
from tests.factories import new_project

START = datetime.now(UTC)
IDLE = {"minutes": 30, "hourly_microusd": 150_000}


class Channel:
    def __init__(self, session, member) -> None:
        self.session, self.slack, self.now, self.owner = session, FakeSlackClient(), START, member.user
        member.user.slack_user_id = "U_OWNER"
        self.project = new_project(session, member, title="Rover")
        self.project.slack_channel_id = self.slack.create_channel("rover")
        self.edits = 0
        edit = self.slack.update_message

        def update(*args, **kwargs):
            self.edits += 1
            edit(*args, **kwargs)

        self.slack.update_message = update

    def hears(self, action: str, *names: str, after: timedelta = timedelta(), **payload) -> None:
        """Krater writes a notice about each of these jobs, `after` the last, and then posts."""
        self.now += after
        for n, name in enumerate(names):
            said = {"job_id": name, "job_name": name, "owner_id": str(self.owner.id), **payload}
            at = self.now + timedelta(microseconds=n)
            self.session.add(AuditEvent(action=action, project_id=self.project.id, payload=said, created_at=at))
        self.session.flush()
        self.sync()

    def sync(self) -> None:
        slack_notify.sync_box_notifications(self.session, self.slack, now=self.now)

    @staticmethod
    def _texts(messages) -> list[str]:
        return [" ".join(block["text"]["text"] for block in message["blocks"]) for message in messages.values()]

    @property
    def messages(self) -> list[str]:
        return self._texts(self.slack.messages)

    @property
    def replies(self) -> list[str]:
        return self._texts(self.slack.replies)


@pytest.fixture
def submitted(monkeypatch) -> dict[str, datetime]:
    """When each job was submitted, by name. The others: nobody knows."""
    times: dict[str, datetime] = {}
    monkeypatch.setattr(job_notices, "submitted", lambda session, event: times.get(event.payload["job_name"]))
    return times


@pytest.fixture
def channel(db_session, member) -> Channel:
    return Channel(db_session, member)


SWEEP = [f"gen-{n}" for n in range(13)]


def test_thirteen_similar_jobs_give_one_warning(channel) -> None:
    channel.hears(AUDIT_JOB_IDLE, *SWEEP[:4], **IDLE)
    channel.hears(AUDIT_JOB_IDLE, *SWEEP[4:], after=timedelta(hours=9), **IDLE)

    (said,) = channel.messages
    assert "*Check 13 jobs*" in said and said.count("<@U_OWNER>") == 1
    assert "|gen-0>, " in said and "|gen-9> and 3 more" in said
    assert channel.edits == 1 and channel.replies == []  # one call for the nine, and nobody is mentioned again


def test_one_warning_keeps_its_own_words(channel) -> None:
    channel.hears(AUDIT_JOB_IDLE, "train", **IDLE)
    channel.hears(AUDIT_JOB_IDLE, "train", after=timedelta(hours=3), **IDLE)
    (said,) = channel.messages
    assert said.startswith(":hourglass: *GPU idle*: <@U_OWNER>, *train*'s GPU has been under 5% use for 30 minutes")


def test_a_job_on_several_machines_counts_once(channel) -> None:
    machines = {"job_name": "train", "whole_id": "c", "machines": 3}
    channel.hears(AUDIT_JOB_IDLE, "machine-2", **IDLE, **machines, idle_machines=[2])
    channel.hears(AUDIT_JOB_IDLE, "machine-1", **IDLE, **machines, idle_machines=[1, 2, 3], after=timedelta(hours=2))
    (said,) = channel.messages
    assert "the GPUs of all 3 machines of *train*" in said and "Check 2 jobs" not in said


def test_another_matter_mentions_the_person_in_the_thread_once(channel) -> None:
    channel.hears(AUDIT_JOB_IDLE, "gen-0", "gen-1", **IDLE)
    late = {"minutes_ago": None, "every_minutes": 10, "after": timedelta(minutes=20)}
    channel.hears(AUDIT_CHECKPOINT_OVERDUE, "gen-0", **late)
    channel.hears(AUDIT_CHECKPOINT_OVERDUE, "gen-1", **late)
    channel.hears(AUDIT_TRANSFER_WARNING, "gen-1", transfer_cents=1100, percent=11, budget_cents=10_000)

    (said,) = channel.messages
    assert "*GPU idle*" in said and "*Checkpoints not saving*" in said and "|gen-1> ($11.00)" in said
    late, costly = channel.replies
    assert late.startswith(":floppy_disk: *Checkpoints not saving*: <@U_OWNER>, *gen-0*")
    assert "*Data transfer cost*: <@U_OWNER>" in costly


def test_other_jobs_share_a_message_only_for_an_hour(channel) -> None:
    channel.hears(AUDIT_JOB_IDLE, "alpha", **IDLE)
    channel.hears(AUDIT_JOB_IDLE, "beta", after=timedelta(minutes=50), **IDLE)
    assert len(channel.messages) == 1
    channel.hears(AUDIT_JOB_IDLE, "gamma", after=timedelta(minutes=50), **IDLE)
    assert len(channel.messages) == 2
    channel.hears(AUDIT_JOB_IDLE, "alpha", after=timedelta(hours=25), **IDLE)  # a day later it is news again
    assert len(channel.messages) == 3


def test_a_sweep_that_joined_another_jobs_message_stays_in_it(channel) -> None:
    channel.hears(AUDIT_JOB_IDLE, "alpha", **IDLE)
    channel.hears(AUDIT_JOB_IDLE, "gen-0", after=timedelta(minutes=5), **IDLE)
    channel.hears(AUDIT_JOB_IDLE, "gen-1", after=timedelta(hours=5), **IDLE)
    assert len(channel.messages) == 1 and "*Check 3 jobs*" in channel.messages[0]


def test_somebody_elses_jobs_get_a_message_of_their_own(channel, make_actor) -> None:
    channel.hears(AUDIT_JOB_IDLE, "gen-0", **IDLE)
    channel.owner = make_actor(slack_user_id="U_OTHER").user
    channel.hears(AUDIT_JOB_IDLE, "gen-1", **IDLE)
    assert ["<@U_OTHER>" in said for said in channel.messages] == [False, True]


def _ends(channel, *names, state="succeeded", reason="Finished.", **more) -> None:
    channel.hears(AUDIT_JOB_ENDED, *names, state=state, reason=reason, spend_cents=100, **more)


def test_a_sweeps_finished_jobs_share_a_message_and_its_failures_dont_hide_in_it(channel) -> None:
    _ends(channel, "gen-0", "gen-1")
    _ends(channel, "gen-2", after=timedelta(hours=2))
    _ends(channel, "gen-3", state="failed", reason="Exited with 1.")
    finished, failed = channel.messages
    assert "*3 jobs finished*: <@U_OWNER>" in finished and "about $3.00" in finished
    assert "*Job failed*: <@U_OWNER>, *gen-3*: Exited with 1." in failed


def test_the_same_failure_is_one_message_and_another_one_is_new(channel) -> None:
    _ends(channel, *SWEEP[:5], state="failed", reason="Stopped at its spend cap: it had cost $5.01 of its $5.00.")
    capped = "Stopped at its spend cap: it had cost $5.02 of its $5.00."
    _ends(channel, "gen-5", state="failed", reason=capped, after=timedelta(minutes=30))
    (same,) = channel.messages
    assert "*6 jobs failed*" in same and "spend cap" in same

    _ends(channel, "gen-6", state="failed", reason="Exited with 1.")
    assert len(channel.messages) == 2
    _ends(channel, "gen-7", state="failed", reason=capped, after=timedelta(hours=1))  # later: seen, not edited in
    assert len(channel.messages) == 3 and channel.replies == []


@pytest.mark.parametrize("state", ["failed", "succeeded"])
def test_what_became_of_a_second_try_is_a_new_message(channel, submitted, state) -> None:
    _ends(channel, "train", state=state, reason="Exited with 1.")
    submitted["train"] = START + timedelta(minutes=10)
    _ends(channel, "train", state=state, reason="Exited with 1.", after=timedelta(minutes=20))
    assert len(channel.messages) == 2


def test_a_sweep_submitted_together_shares_its_messages(channel, submitted) -> None:
    submitted.update({name: START - timedelta(minutes=n) for n, name in enumerate(SWEEP)})
    _ends(channel, "gen-0", state="failed", reason="Exited with 1.")
    _ends(channel, *SWEEP[1:], state="failed", reason="Exited with 1.", after=timedelta(minutes=5))
    (said,) = channel.messages
    assert "*13 jobs failed*" in said


def test_unrelated_jobs_that_fail_alike_share_only_a_message_that_isnt_posted_yet(channel) -> None:
    _ends(channel, "alpha", "beta", state="failed", reason="Exited with 1.")
    assert len(channel.messages) == 1
    _ends(channel, "gamma", state="failed", reason="Exited with 1.", after=timedelta(minutes=5))
    assert len(channel.messages) == 2


def test_when_a_job_was_submitted_comes_from_its_row(db_session) -> None:
    row, asked = SimpleNamespace(created_at=START), []
    session = SimpleNamespace(get=lambda model, key: asked.append(key) or row)
    key = uuid.uuid4()
    assert job_notices.submitted(session, AuditEvent(payload={"job_id": str(key)})) == START and asked == [key]
    assert job_notices.submitted(session, AuditEvent(payload={"job_id": "j"})) is None
    assert job_notices.submitted(db_session, AuditEvent(payload={"job_id": str(key)})) is None


def test_a_lost_machine_is_one_message_until_the_job_fails(channel) -> None:
    channel.hears(AUDIT_LOST, "train", number=3, machines=10)
    channel.hears(AUDIT_BACK, "train", minutes=4, machines=10, after=timedelta(minutes=4))
    (said,) = channel.messages
    assert "*Running again*" in said and "all 10 machines" in said
    channel.hears(AUDIT_LOST, "train", number=5, machines=10, after=timedelta(hours=1))
    (said,) = channel.messages
    assert "lost machine 5 of 10" in said and "happened 2 times" in said
    _ends(channel, "train", state="failed", reason="It lost machines 5 times within an hour.", machines=10)
    assert "*Job failed*" in channel.messages[1]


def test_when_the_message_is_gone_the_new_notices_get_one(channel) -> None:
    channel.hears(AUDIT_JOB_IDLE, "gen-0", **IDLE)
    channel.slack.messages.clear()
    channel.hears(AUDIT_JOB_IDLE, "gen-1", after=timedelta(minutes=1), **IDLE)
    channel.hears(AUDIT_JOB_IDLE, "gen-2", after=timedelta(minutes=1), **IDLE)
    (said,) = channel.messages
    assert "gen-0" not in said and "gen-1" in said and "gen-2" in said


def test_each_notice_goes_once_though_slack_fails(channel, db_session, monkeypatch) -> None:
    channel.hears(AUDIT_JOB_IDLE, "gen-0", **IDLE)
    post = channel.slack.post_message

    def away(*args, **kwargs):
        raise SlackUnavailableError("away")

    monkeypatch.setattr(channel.slack, "post_message", away)
    with pytest.raises(SlackUnavailableError):  # after the edit, at the reply
        channel.hears(AUDIT_CHECKPOINT_OVERDUE, "gen-0", minutes_ago=None, every_minutes=10)
    monkeypatch.setattr(channel.slack, "post_message", post)
    channel.sync()
    channel.sync()
    assert len(channel.messages) == len(channel.replies) == 1
    assert db_session.scalar(sa.select(sa.func.count()).select_from(SlackNotification)) == 2

    def refuses(*args, **kwargs):
        raise SlackRequestFailedError("no")

    monkeypatch.setattr(channel.slack, "post_message", refuses)
    _ends(channel, "gen-0", state="failed", reason="Exited with 1.")
    monkeypatch.setattr(channel.slack, "post_message", post)
    channel.sync()
    assert "*Job failed*" in channel.messages[-1]


@pytest.mark.parametrize(
    ("name", "same"),
    [("gen-12", "gen"), ("gen-12 (machine 3)", "gen"), ("train", "train"), ("v2", "v2"), ("a-b", "a-b")],
)
def test_a_sweeps_jobs_are_known_by_their_names(name, same) -> None:
    assert job_notices.family(name) == same


LOST = {"unsaved": "2 output files (1.5 GB) weren't saved.", "unsaved_certain": True}
MAYBE = {"unsaved": "Krater has no log of its last run, so its files may be missing too.", "unsaved_certain": False}


def test_a_finished_job_without_all_of_its_files_says_so(channel) -> None:
    _ends(channel, "train", **LOST)
    _ends(channel, "eval", after=timedelta(hours=2), **MAYBE)
    lost, maybe = channel.messages
    assert lost.startswith(":warning: *Job finished, but files weren't saved*: <@U_OWNER>, *train*. 2 output files")
    assert "|See what was saved and how to go on>" in lost
    assert maybe.startswith(":warning: *Job finished, but files may be missing*: <@U_OWNER>, *eval*. Krater has no")


def test_a_failed_job_without_all_of_its_files_says_so(channel) -> None:
    _ends(channel, "train", state="failed", reason="Exited with 1.", **LOST)
    (said,) = channel.messages
    assert "*Job failed*: <@U_OWNER>, *train*: Exited with 1. 2 output files (1.5 GB) weren't saved. It cost" in said


@pytest.mark.parametrize("state, says", [("succeeded", "2 jobs finished, but files"), ("failed", "2 jobs failed*")])
def test_lost_files_never_hide_in_a_message_about_jobs_that_ended_the_same_way(channel, state, says) -> None:
    _ends(channel, "gen-0", "gen-1", state=state)
    _ends(channel, "gen-2", "gen-3", state=state, after=timedelta(minutes=5), **LOST)
    plain, lost = channel.messages  # a new message, which mentions its owner, and not an edit
    assert "missing" not in plain and channel.edits == 0
    assert says in lost and "missing" in lost and "gen-2" in lost and "<@U_OWNER>" in lost
