"""The weekly Slack message about an unsubmitted draft (`krater.services.draft_reminders`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import AuditEvent, DraftReminder, Project, ProjectMember, ReviewDecision, RevisionKind
from krater.services import draft_reminders, projects, repo_access, site_settings, submit_checks
from krater.services.actor import GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import NotAllowed, ValidationFailed
from krater.slack import FakeSlackClient, SlackRequestFailedError, SlackUnavailableError
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, Access
from krater.weave import WeaveUnavailableError
from tests.factories import approved_project, draft_project
from tests.services.conftest import add_to_team
from tests.services.test_drafts import admin, builder, lead, say  # noqa: F401 -- fixtures
from tests.slack.fake_server import DROP, fake_slack_server

REPO = "https://github.com/someone/rover"
NOW = datetime(2026, 12, 22, 15, tzinfo=UTC)
DAY = timedelta(days=1)
LEAD, BUILDER = "U100", "U101"


class Slack(FakeSlackClient):
    """Records who got what, and can refuse or break for one account."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []
        self.fails: dict[str, Exception] = {}

    def post_message(self, channel_id: str, *, blocks: list[dict], text: str) -> str:
        if channel_id in self.fails:
            raise self.fails[channel_id]
        self.sent.append((channel_id, text))
        return super().post_message(channel_id, blocks=blocks, text=text)

    @property
    def to(self) -> list[str]:
        return [channel for channel, _ in self.sent]


@pytest.fixture
def slack() -> Slack:
    return Slack()


@pytest.fixture(autouse=True)
def turned_on(db_session: Session) -> None:
    site_settings.current(db_session).draft_reminders_enabled = True
    db_session.flush()


@pytest.fixture
def idle_draft(db_session: Session, lead: Actor):  # noqa: F811
    """Factory: a complete draft of `lead` that nobody saved for `days`."""

    def _make(days: float = 8, actor: Actor | None = None, **fields) -> Project:
        project = draft_project(db_session, actor or lead, **fields)
        project.current_revision.edited_at = NOW - days * DAY
        db_session.flush()
        return project

    return _make


@pytest.fixture
def send(db_session: Session, weave, slack: Slack):
    def _send(now: datetime = NOW, repository=lambda url: Access(NOT_CHECKED), **kwargs) -> draft_reminders.Result:
        return draft_reminders.run(db_session, weave, slack, repository, now=now, **kwargs)

    return _send


def reminders(db_session: Session) -> list[DraftReminder]:
    return list(db_session.scalars(sa.select(DraftReminder).order_by(DraftReminder.created_at)))


# -- Who, and when ---------------------------------------------------------------------------------------------------


def test_they_start_off(db_session: Session) -> None:
    row = site_settings.current(db_session)
    db_session.delete(row)
    db_session.flush()

    row = site_settings.current(db_session)

    assert (row.draft_reminders_enabled, row.draft_reminder_idle_days, row.draft_reminder_max) == (False, 7, 3)


def test_off_sends_and_records_nothing(db_session: Session, idle_draft, send, slack: Slack) -> None:
    site_settings.current(db_session).draft_reminders_enabled = False
    idle_draft()

    assert send() == draft_reminders.Result()
    assert slack.sent == []
    assert reminders(db_session) == []


def test_every_team_member_gets_one_and_an_invited_person_doesnt(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    builder: Actor,  # noqa: F811
    make_actor,
) -> None:
    project = idle_draft()
    add_to_team(db_session, project, builder)
    invited = make_actor(groups=frozenset({GROUP_MEMBER}), slack_user_id="U102")
    add_to_team(db_session, project, invited).accepted_at = None
    db_session.flush()
    db_session.refresh(project)

    result = send()

    assert sorted(slack.to) == [LEAD, BUILDER]
    assert (result.reminded, result.messages) == (1, 2)
    (row,) = reminders(db_session)
    assert (row.project_id, row.revision_id, row.number, row.delivered) == (
        project.id,
        project.current_revision_id,
        1,
        2,
    )


@pytest.mark.parametrize(("days", "messages"), [(6.9, 0), (7, 1)])
def test_only_a_draft_left_alone_for_the_idle_days(idle_draft, send, days: float, messages: int) -> None:
    idle_draft(days)

    assert send().messages == messages


def test_the_idle_days_are_a_setting(db_session: Session, idle_draft, send) -> None:
    site_settings.current(db_session).draft_reminder_idle_days = 14
    idle_draft(10)

    assert send().messages == 0


def test_at_most_one_a_week_and_then_the_maximum(db_session: Session, idle_draft, send, slack: Slack) -> None:
    idle_draft()

    sent_on = [day for day in range(40) if send(NOW + day * DAY).messages]

    assert sent_on == [0, 7, 14]
    assert [row.number for row in reminders(db_session)] == [1, 2, 3]
    assert "reminder 1 of at most 3" in slack.sent[0][1]
    assert "This is the last reminder" in slack.sent[2][1]


def test_a_save_starts_the_idle_days_again_but_not_the_count(db_session: Session, idle_draft, send) -> None:
    project = idle_draft()
    assert send().messages == 1
    project.current_revision.edited_at = NOW + 6 * DAY
    db_session.flush()

    assert send(NOW + 8 * DAY).messages == 0
    assert send(NOW + 13 * DAY).messages == 1
    assert [row.number for row in reminders(db_session)] == [1, 2]


def test_a_submit_stops_them_and_a_rejection_starts_a_new_count(
    db_session: Session,
    idle_draft,
    send,
    lead: Actor,  # noqa: F811
    admin: Actor,  # noqa: F811
    weave,
) -> None:
    project = idle_draft()
    assert send().messages == 1
    projects.submit(db_session, lead, project=project, criteria_read=True)

    assert send(NOW + 30 * DAY).messages == 0

    projects.admin_decide(
        db_session,
        admin,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        reason="Say more.",
        weave_client=weave,
    )
    project.current_revision.edited_at = NOW + 30 * DAY
    db_session.flush()
    assert send(NOW + 40 * DAY).messages == 1
    assert [row.number for row in reminders(db_session)] == [1, 1]


def test_a_withdrawal_stops_them(db_session: Session, idle_draft, send, lead: Actor) -> None:  # noqa: F811
    projects.withdraw(db_session, lead, project=idle_draft())

    assert send().messages == 0


def test_an_amendment_draft_gets_one_too(
    db_session: Session,
    make_actor,
    lead: Actor,  # noqa: F811
    weave,
    send,
    slack: Slack,
) -> None:
    reviewer = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    project = approved_project(db_session, weave, reviewer, lead)
    projects.start_amendment(db_session, lead, project=project).edited_at = NOW - 8 * DAY
    db_session.flush()

    assert send().messages == 1
    assert "Your amendment to" in slack.sent[0][1]
    assert "your project stays approved" in slack.sent[0][1]


def test_a_run_reminds_a_few_teams_and_the_next_one_goes_on(idle_draft, send) -> None:
    for days in (30, 20, 10):
        idle_draft(days)

    assert [send(limit=2).reminded, send(limit=2).reminded, send(limit=2).reminded] == [2, 1, 0]


# -- Never twice -----------------------------------------------------------------------------------------------------


def test_a_crash_while_sending_never_sends_it_again(db_session: Session, idle_draft, send, slack: Slack) -> None:
    idle_draft()
    slack.fails[LEAD] = RuntimeError("the worker died")

    with pytest.raises(RuntimeError):
        send()
    db_session.rollback()

    (row,) = reminders(db_session)  # committed before the message
    assert row.delivered == 0
    slack.fails.clear()
    assert send(NOW + timedelta(hours=1)).messages == 0
    assert send(NOW + 7 * DAY).messages == 1


def test_it_works_in_a_worker_session_that_holds_nothing_yet(
    db_session: Session, idle_draft, send, slack: Slack
) -> None:
    idle_draft()
    db_session.expunge_all()  # so `run` loads the project itself, then locks it

    assert send().messages == 1
    assert slack.to == [LEAD]


def test_one_refused_member_doesnt_stop_the_others(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    builder: Actor,  # noqa: F811
) -> None:
    project = idle_draft()
    add_to_team(db_session, project, builder)
    db_session.refresh(project)
    slack.fails[LEAD] = SlackRequestFailedError("user_not_found", code="user_not_found", refused=True)

    result = send()

    assert slack.to == [BUILDER]
    assert (result.messages, result.problems) == (1, [])
    assert reminders(db_session)[0].delivered == 1


def test_slack_down_stops_the_run_after_one_team(db_session: Session, idle_draft, send, slack: Slack) -> None:
    idle_draft(30)
    idle_draft(20)
    slack.fails[LEAD] = SlackUnavailableError("timed out")

    result = send()

    assert result.problems
    assert len(reminders(db_session)) == 1  # the other team's is still due
    slack.fails.clear()
    assert send(NOW + timedelta(hours=1)).reminded == 1


@pytest.fixture
def server():
    with fake_slack_server() as fake:
        yield fake


@pytest.fixture
def send_live(db_session: Session, weave, server):
    """`send` through the real Slack client, to a local server."""

    def _send(now: datetime = NOW) -> draft_reminders.Result:
        return draft_reminders.run(db_session, weave, server.client, lambda url: Access(NOT_CHECKED), now=now)

    return _send


@pytest.mark.parametrize(
    ("status", "error"),
    [(200, "token_revoked"), (200, "invalid_auth"), (200, "missing_scope"), (200, "ratelimited"), (429, "ratelimited")],
)
def test_an_error_that_would_meet_everyone_stops_the_run_and_uses_up_no_reminder(
    db_session: Session, idle_draft, server, send_live, status: int, error: str
) -> None:
    for days in (30, 20, 10):
        idle_draft(days)
    server.answer = (status, {"ok": False, "error": error})

    result = send_live()

    assert server.calls == [LEAD]
    assert (result.reminded, result.messages) == (0, 0)
    assert result.problems == [f"Slack refused a message ({error}), so the rest of the reminders wait"]
    assert reminders(db_session) == []
    server.answer = (200, {"ok": True, "ts": "1.0"})
    assert send_live(NOW + timedelta(hours=1)).reminded == 3  # all still due


@pytest.mark.parametrize("answer", [(503, "<html>down</html>"), (200, {"ok": False, "error": "internal_error"}), DROP])
def test_an_unclear_answer_stops_the_run_and_never_sends_again(
    db_session: Session, idle_draft, server, send_live, answer
) -> None:
    first = idle_draft(30)
    idle_draft(20)
    server.answer = answer

    result = send_live()

    assert server.calls == [LEAD]
    assert (result.reminded, result.messages, len(result.problems)) == (1, 0, 1)
    assert [row.project_id for row in reminders(db_session)] == [first.id]
    server.answer = (200, {"ok": True, "ts": "1.0"})
    assert send_live(NOW + timedelta(hours=1)).reminded == 1  # only the other team
    assert server.calls == [LEAD, LEAD]


def test_a_member_slack_refuses_live_doesnt_stop_the_others(
    db_session: Session,
    idle_draft,
    server,
    send_live,
    builder: Actor,  # noqa: F811
) -> None:
    add_to_team(db_session, idle_draft(), builder)
    server.answers[LEAD] = (200, {"ok": False, "error": "user_not_found"})

    result = send_live()

    assert server.calls == [LEAD, BUILDER]
    assert (result.messages, result.problems) == (1, [])


def test_a_reminder_somebody_got_counts_when_slack_then_refuses(
    db_session: Session,
    idle_draft,
    server,
    send_live,
    builder: Actor,  # noqa: F811
) -> None:
    add_to_team(db_session, idle_draft(), builder)
    server.answers[BUILDER] = (429, {"ok": False, "error": "ratelimited"})

    result = send_live()

    assert (result.reminded, result.messages, len(result.problems)) == (1, 1, 1)
    assert send_live(NOW + timedelta(hours=1)).messages == 0


def _refuse(slack: Slack, *slack_ids: str) -> None:
    for slack_id in slack_ids:
        slack.fails[slack_id] = SlackRequestFailedError("no", code="channel_not_found", refused=True)


def test_a_team_slack_refuses_entirely_waits_a_week_and_reaches_the_maximum(
    db_session: Session, idle_draft, send, slack: Slack
) -> None:
    project = idle_draft()
    _refuse(slack, LEAD)

    runs = {day: send(NOW + day * DAY) for day in range(30)}

    assert [day for day, result in runs.items() if result.reminded] == [0, 7, 14]
    assert all(result.problems == [] for result in runs.values())
    assert [(row.project_id, row.number, row.delivered) for row in reminders(db_session)] == [
        (project.id, number, 0) for number in (1, 2, 3)
    ]


def test_teams_slack_always_refuses_dont_starve_the_others(
    idle_draft,
    send,
    slack: Slack,
    builder: Actor,  # noqa: F811
) -> None:
    for days in (50, 40, 30, 20):
        idle_draft(days)
    idle_draft(10, actor=builder)
    _refuse(slack, LEAD)

    results = [send(NOW + hours * timedelta(hours=1), limit=2) for hours in range(3)]

    assert slack.to == [BUILDER]
    assert [result.problems for result in results] == [[], [], []]


def _refuse_with(slack: Slack, slack_id: str, code: str) -> None:
    slack.fails[slack_id] = SlackRequestFailedError("no", code=code, refused=True)


def test_an_error_krater_doesnt_know_ends_that_team_and_the_run_goes_on(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    builder: Actor,  # noqa: F811
) -> None:
    idle_draft(30)
    idle_draft(20, actor=builder)
    _refuse_with(slack, LEAD, "something_new")

    result = send()

    assert slack.to == [BUILDER]
    assert (result.reminded, result.messages) == (2, 1)
    assert result.problems == ["Slack refused a message (something_new)"]
    assert [row.delivered for row in reminders(db_session)].count(0) == 1
    assert send(NOW + timedelta(hours=1)) == draft_reminders.Result()  # not tried again at each run


@pytest.mark.parametrize(("codes", "messages"), [(("new_one", "new_one"), 0), (("new_one", "another"), 1)])
def test_a_second_team_with_the_same_unknown_error_stops_the_run(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    make_actor,
    weave,
    builder: Actor,  # noqa: F811
    codes: tuple[str, str],
    messages: int,
) -> None:
    for n, code in enumerate(codes):
        member = make_actor(groups=frozenset({GROUP_MEMBER}))
        say(weave, member, slack_id=f"U20{n}")
        idle_draft(40 - n, actor=member)
        _refuse_with(slack, f"U20{n}", code)
    idle_draft(10, actor=builder)

    result = send()

    assert result.messages == messages
    assert len(result.problems) == 2
    assert len(reminders(db_session)) == 2 + messages


def test_a_lookup_that_works_starts_the_failure_count_again(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    make_actor,
    weave,
    lead: Actor,  # noqa: F811
    builder: Actor,  # noqa: F811
    monkeypatch,
) -> None:
    """Three teams, each with a member Weave answers about and one it can't: Weave isn't down."""
    broken = set()
    for days in (40, 30, 20):
        project = idle_draft(days)
        member = make_actor(groups=frozenset({GROUP_MEMBER}))
        broken.add(member.user.weave_sub)
        add_to_team(db_session, project, member)
        db_session.refresh(project)
    idle_draft(10, actor=builder)
    lookup = weave.get_user

    def get_user(sub: str, *, fresh: bool = False):
        if sub in broken:
            raise WeaveUnavailableError("a malformed record")
        return lookup(sub, fresh=fresh)

    monkeypatch.setattr(weave, "get_user", get_user)

    result = send()

    assert slack.to == [BUILDER]
    assert result.problems == ["Weave didn't answer about a member of 3 team(s), so their reminders wait"]


def test_one_member_weave_cant_answer_about_only_holds_up_their_own_teams(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    lead: Actor,  # noqa: F811
    builder: Actor,  # noqa: F811
    weave,
    monkeypatch,
) -> None:
    lookup, asked = weave.get_user, []

    def get_user(sub: str, *, fresh: bool = False):
        asked.append(sub)
        if sub == lead.user.weave_sub:
            raise WeaveUnavailableError("a malformed record")
        return lookup(sub, fresh=fresh)

    monkeypatch.setattr(weave, "get_user", get_user)
    for days in (50, 40, 30, 20):
        idle_draft(days)
    other = idle_draft(10, actor=builder)

    result = send()

    assert slack.to == [BUILDER]
    assert [row.project_id for row in reminders(db_session)] == [other.id]
    assert result.problems == ["Weave didn't answer about a member of 4 team(s), so their reminders wait"]
    assert asked.count(lead.user.weave_sub) == 1


def test_weave_down_stops_the_run_after_three_lookups(
    db_session: Session, idle_draft, slack: Slack, make_actor
) -> None:
    asked = []

    class Down:
        def get_user(self, sub: str, *, fresh: bool = False):
            asked.append(sub)
            raise WeaveUnavailableError("down")

    for _ in range(5):
        idle_draft(actor=make_actor(groups=frozenset({GROUP_MEMBER})))

    result = draft_reminders.run(db_session, Down(), slack, lambda url: Access(NOT_CHECKED), now=NOW)

    assert len(asked) == 3
    assert "Weave couldn't be reached, so the rest of the draft reminders wait" in result.problems
    assert reminders(db_session) == []


def test_weave_down_records_nothing(db_session: Session, idle_draft, slack: Slack) -> None:
    idle_draft()

    class Down:
        def get_user(self, sub: str, *, fresh: bool = False):
            raise WeaveUnavailableError("down")

    result = draft_reminders.run(db_session, Down(), slack, lambda url: Access(NOT_CHECKED), now=NOW)

    assert result.problems
    assert reminders(db_session) == []
    assert slack.sent == []


@pytest.mark.parametrize("meanwhile", ["submit", "withdraw", "save", "turned off"])
def test_what_happens_while_krater_checks_stops_the_message(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    lead: Actor,  # noqa: F811
    meanwhile: str,
) -> None:
    project = idle_draft(repo_url=REPO)

    def repository(url: str) -> Access:
        if meanwhile == "submit":
            projects.submit(db_session, lead, project=project, criteria_read=True)
        elif meanwhile == "withdraw":
            projects.withdraw(db_session, lead, project=project)
        elif meanwhile == "save":
            project.current_revision.edited_at = NOW
        else:
            site_settings.current(db_session).draft_reminders_enabled = False
        db_session.commit()
        return Access(NOT_CHECKED)

    assert send(repository=repository).messages == 0
    assert slack.sent == []
    assert reminders(db_session) == []


def _leave(db_session: Session, project: Project, actor: Actor) -> None:
    """`actor` leaves in another session, so this one's `project.members` is out of date."""
    db_session.execute(
        sa.delete(ProjectMember)
        .where(ProjectMember.project_id == project.id, ProjectMember.user_id == actor.user.id)
        .execution_options(synchronize_session=False)
    )


def test_someone_who_leaves_while_krater_checks_gets_nothing(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    builder: Actor,  # noqa: F811
) -> None:
    project = idle_draft(repo_url=REPO)
    add_to_team(db_session, project, builder)
    db_session.refresh(project)

    send(repository=lambda url: _leave(db_session, project, builder) or Access(NOT_CHECKED))

    assert slack.to == [LEAD]


def test_nobody_left_to_message_means_no_reminder(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    lead: Actor,  # noqa: F811
    builder: Actor,  # noqa: F811
    weave,
) -> None:
    say(weave, lead, slack_id=None)
    project = idle_draft(repo_url=REPO)
    add_to_team(db_session, project, builder)
    db_session.refresh(project)

    result = send(repository=lambda url: _leave(db_session, project, builder) or Access(NOT_CHECKED))

    assert (slack.to, result.reminded) == ([], 0)
    assert reminders(db_session) == []


@pytest.mark.parametrize("meanwhile", ["submit", "withdraw", "leave"])
def test_what_happens_between_two_messages_stops_the_next(
    db_session: Session,
    idle_draft,
    weave,
    lead: Actor,  # noqa: F811
    builder: Actor,  # noqa: F811
    meanwhile: str,
) -> None:
    project = idle_draft()
    add_to_team(db_session, project, builder)
    db_session.refresh(project)

    class Meanwhile(Slack):
        def post_message(self, channel_id: str, *, blocks: list[dict], text: str) -> str:
            ts = super().post_message(channel_id, blocks=blocks, text=text)
            if meanwhile == "submit":
                projects.submit(db_session, lead, project=project, criteria_read=True)
            elif meanwhile == "withdraw":
                projects.withdraw(db_session, lead, project=project)
            else:
                _leave(db_session, project, builder)
            db_session.commit()
            return ts

    slack = Meanwhile()
    result = draft_reminders.run(db_session, weave, slack, lambda url: Access(NOT_CHECKED), now=NOW)

    assert slack.to == [LEAD]
    assert (result.reminded, result.messages) == (1, 1)


def test_it_goes_to_the_account_weave_gives_now(idle_draft, send, slack: Slack, lead: Actor, weave) -> None:  # noqa: F811
    say(weave, lead, slack_id="UNEW")
    idle_draft()

    send()

    assert slack.to == ["UNEW"]


def test_a_stored_account_weave_no_longer_gives_gets_nothing(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    lead: Actor,  # noqa: F811
    weave,
) -> None:
    say(weave, lead, slack_id=None)
    idle_draft()

    assert send().messages == 0
    assert lead.user.slack_user_id == LEAD
    assert reminders(db_session) == []


def test_more_drafts_take_no_more_queries_to_find_the_due_ones(db_session: Session, idle_draft) -> None:
    def queries() -> int:
        db_session.flush()
        db_session.expire_all()
        count = []
        listen = (db_session.connection(), "before_cursor_execute", lambda *args: count.append(args[2]))
        sa.event.listen(*listen)
        try:
            draft_reminders.due(db_session, now=NOW)
        finally:
            sa.event.remove(*listen)
        return len(count)

    idle_draft()
    before = queries()
    for _ in range(4):
        idle_draft()

    assert queries() == before


def test_a_team_with_no_slack_account_uses_up_no_reminder(
    db_session: Session, idle_draft, send, make_actor, weave
) -> None:
    member = make_actor(groups=frozenset({GROUP_MEMBER}))
    idle_draft(actor=member, repo_url=REPO)

    result = send(repository=lambda url: pytest.fail("asked Stash for nobody"))

    assert result.reminded == 0
    assert reminders(db_session) == []


def test_someone_weave_no_longer_lists_is_skipped(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    lead: Actor,  # noqa: F811
    builder: Actor,  # noqa: F811
    weave,
) -> None:
    project = idle_draft()
    add_to_team(db_session, project, builder)
    db_session.refresh(project)
    weave.set_active(lead.user.weave_sub, False)

    send()

    assert slack.to == [BUILDER]


# -- What it says ----------------------------------------------------------------------------------------------------


def test_it_says_saving_isnt_sending_and_nothing_stops_them(idle_draft, send, slack: Slack) -> None:
    project = idle_draft(title="Rover <!channel> & co")

    send()

    text = slack.sent[0][1]
    assert f"/projects/{project.id}/edit?check=1|Rover &lt;!channel&gt; &amp; co>" in text
    assert "Saving doesn't send it" in text
    assert "Submitting isn't final" in text
    assert "Krater knows of nothing that stops you" in text
    assert "Before you can submit" not in text


def test_it_lists_each_blocker(idle_draft, send, slack: Slack, lead: Actor, weave, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "weave_issuer", "https://weave.example.test")
    say(weave, lead, slack_member=False, demographics_answered=False)
    project = idle_draft(summary="", repo_url=REPO)

    send(repository=lambda url: Access(NEEDS_ACCESS, "pwlbot"))

    text = slack.sent[0][1]
    assert "• 1 answer missing or too long." in text
    assert f"/projects/{project.id}/edit?check=1|Show them>" in text
    assert "• Join the Patchwork Labs Slack and accept the code of conduct." in text
    assert "• Answer the demographics form in Weave." in text
    assert "weave.example.test/profile/demographics?return_to=" in text
    assert "• Krater can't read this repository." in text
    assert text.count("Krater can't read") == 1
    assert "invite pwlbot" in text
    assert "Krater knows of nothing" not in text


def test_each_member_reads_only_their_own_blockers(
    db_session: Session,
    idle_draft,
    send,
    slack: Slack,
    builder: Actor,  # noqa: F811
    weave,
) -> None:
    project = idle_draft()
    add_to_team(db_session, project, builder)
    db_session.refresh(project)
    say(weave, builder, demographics_answered=False)

    send()

    texts = dict(slack.sent)
    assert "demographics" not in texts[LEAD]
    assert "demographics" in texts[BUILDER]


def test_stashs_answer_is_kept_for_the_admin_list(idle_draft, send) -> None:
    project = idle_draft(repo_url=REPO)

    send(repository=lambda url: Access(NEEDS_ACCESS, "pwlbot"))

    known = repo_access.last_known(project, project.current_revision)
    assert (known.result, known.at) == (NEEDS_ACCESS, NOW)


def test_the_preview_is_the_message_without_slack_markup() -> None:
    text = "\n".join(draft_reminders.preview(3))

    assert "Your proposal Example project is saved in Krater as a draft." in text
    assert "2 answers missing or too long" in text
    assert "invite pwlbot" in text
    assert "reminder 1 of at most 3" in text
    assert submit_checks.not_final(RevisionKind.PROPOSAL) in text
    assert not set("<>*|") & set(text)


# -- The settings ----------------------------------------------------------------------------------------------------


def _set(db_session: Session, actor: Actor, **changes) -> None:
    fields = {"enabled": True, "idle_days": "7", "maximum": "3", "reason": "Read the text."}
    site_settings.set_draft_reminders(db_session, actor, **{**fields, **changes})


def test_an_admin_changes_them_with_a_reason_and_an_audit_event(
    db_session: Session,
    admin: Actor,  # noqa: F811
) -> None:
    _set(db_session, admin, enabled=False, idle_days="10", maximum="3")

    row = site_settings.current(db_session)
    assert (row.draft_reminders_enabled, row.draft_reminder_idle_days, row.draft_reminder_max) == (False, 10, 3)
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == site_settings.AUDIT_UPDATE)).one()
    assert event.reason == "Read the text."
    assert event.payload["changed"] == {
        "draft_reminders_enabled": {"old": True, "new": False},
        "draft_reminder_idle_days": {"old": 7, "new": 10},
    }


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"idle_days": "0"}, "draft_reminder_idle_days"),
        ({"idle_days": "soon"}, "draft_reminder_idle_days"),
        ({"maximum": "11"}, "draft_reminder_max"),
        ({"reason": " "}, "reason"),
    ],
)
def test_bad_settings_are_refused(db_session: Session, admin: Actor, changes: dict, field: str) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _set(db_session, admin, **changes)

    assert set(refused.value.errors) == {field}


def test_only_an_admin_may_change_them(db_session: Session, make_actor) -> None:
    with pytest.raises(NotAllowed):
        _set(db_session, make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER})))
