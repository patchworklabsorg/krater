"""The admin list of unsubmitted drafts and their blockers (`krater.services.drafts`)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ProjectStatus, ReviewDecision, RevisionKind
from krater.services import drafts, projects, repo_access
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import NotAllowed
from krater.slack import FakeSlackClient
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, READABLE, Access
from krater.weave import StubWeaveClient, WeaveUnavailableError
from tests.factories import approved_project, draft_project, submitted_project
from tests.services.conftest import add_to_team

REPO = "https://github.com/someone/rover"
NOW = datetime(2026, 12, 22, 15, tzinfo=UTC)


@pytest.fixture
def admin(make_actor) -> Actor:
    return make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))


@pytest.fixture
def lead(make_actor, weave: StubWeaveClient) -> Actor:
    actor = make_actor(groups=frozenset({GROUP_MEMBER}), display_name="Ada Lead", slack_user_id="U100")
    say(weave, actor, slack_id="U100", slack_member=True, demographics_answered=True)
    return actor


@pytest.fixture
def builder(make_actor, weave: StubWeaveClient) -> Actor:
    actor = make_actor(groups=frozenset({GROUP_MEMBER}), display_name="Bea Builder", slack_user_id="U101")
    say(weave, actor, slack_id="U101", slack_member=True, demographics_answered=True)
    return actor


def say(weave: StubWeaveClient, actor: Actor, **fields) -> None:
    """Change what Weave says about `actor`."""
    sub = actor.user.weave_sub
    weave._users_by_sub[sub] = dataclasses.replace(weave._users_by_sub[sub], **fields)


def only(db_session: Session, admin: Actor, weave) -> drafts.WaitingDraft:
    rows = drafts.overview(db_session, admin, weave).rows
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("groups", [{GROUP_MEMBER}, {GROUP_MEMBER, GROUP_REVIEWER}])
def test_only_admins_may_list_them(db_session: Session, make_actor, weave, groups) -> None:
    with pytest.raises(NotAllowed):
        drafts.overview(db_session, make_actor(groups=frozenset(groups)), weave)


def test_it_lists_what_a_submit_would_take_now(
    db_session: Session, make_actor, admin: Actor, lead: Actor, weave
) -> None:
    reviewer = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    proposal = draft_project(db_session, lead)
    amended = approved_project(db_session, weave, reviewer, lead)
    projects.start_amendment(db_session, lead, project=amended)

    submitted_project(db_session, lead)
    approved_project(db_session, weave, reviewer, lead)
    withdrawn = draft_project(db_session, lead)
    projects.withdraw(db_session, lead, project=withdrawn)
    finishing = approved_project(db_session, weave, reviewer, lead)
    projects.start_completion(db_session, lead, project=finishing)

    found = drafts.overview(db_session, admin, weave)

    assert {row.project.id for row in found.rows} == {proposal.id, amended.id}
    assert not found.weave_failed


def test_a_rejected_proposal_waits_again(db_session: Session, admin: Actor, lead: Actor, weave) -> None:
    project = submitted_project(db_session, lead)
    projects.admin_decide(
        db_session,
        admin,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        reason="Why?",
        weave_client=weave,
    )

    row = only(db_session, admin, weave)

    assert row.project.status is ProjectStatus.CHANGES_REQUESTED
    assert row.draft.kind is RevisionKind.PROPOSAL


def test_the_one_left_alone_longest_comes_first(db_session: Session, admin: Actor, lead: Actor, weave) -> None:
    ages = {}
    for days in (3, 30, 10):
        project = draft_project(db_session, lead)
        project.current_revision.edited_at = NOW - timedelta(days=days)
        ages[project.id] = days
    db_session.flush()

    rows = drafts.overview(db_session, admin, weave).rows

    assert [ages[row.project.id] for row in rows] == [30, 10, 3]


def test_a_save_is_the_last_edit(db_session: Session, admin: Actor, lead: Actor, weave) -> None:
    project = draft_project(db_session, lead)
    project.current_revision.edited_at = old = NOW - timedelta(days=30)
    before = datetime.now(UTC)

    projects.update_draft(db_session, lead, project=project, compute_use="More of it.")

    row = only(db_session, admin, weave)
    assert row.edited_at >= before > old
    assert row.edit_recorded


def test_a_draft_from_before_edits_were_recorded_falls_back(db_session, admin: Actor, lead: Actor, weave) -> None:
    project = draft_project(db_session, lead)
    draft = project.current_revision
    draft.edited_at = None
    db_session.flush()

    row = only(db_session, admin, weave)

    assert not row.edit_recorded
    assert row.edited_at == max(draft.created_at, project.updated_at)


def test_a_complete_draft_of_a_cleared_member_is_ready(db_session, admin: Actor, lead: Actor, weave) -> None:
    draft_project(db_session, lead)

    row = only(db_session, admin, weave)

    assert row.state == drafts.READY
    assert [(m.name, m.items) for m in row.members] == [("Ada Lead", [])]
    assert row.repository is None


def test_missing_answers_block_the_whole_team(db_session, admin: Actor, lead: Actor, weave) -> None:
    draft_project(db_session, lead, summary="", training_data="")

    row = only(db_session, admin, weave)

    assert row.state == drafts.BLOCKED
    assert row.answers.title == "2 answers missing or too long"


@pytest.mark.parametrize(
    ("fields", "key"), [({"slack_member": False}, "slack"), ({"demographics_answered": False}, "demographics")]
)
def test_a_members_own_blocker_is_theirs_and_a_teammate_can_submit(
    db_session, admin: Actor, lead: Actor, builder: Actor, weave, fields, key
) -> None:
    say(weave, lead, **fields)
    project = draft_project(db_session, lead)

    alone = only(db_session, admin, weave)
    assert alone.state == drafts.BLOCKED
    assert [item.key for item in alone.members[0].items] == [key]

    add_to_team(db_session, project, builder)
    db_session.refresh(project)
    assert only(db_session, admin, weave).state == drafts.READY


def test_slack_is_never_asked(db_session, admin: Actor, lead: Actor, weave, monkeypatch) -> None:
    monkeypatch.setattr(FakeSlackClient, "get_user_info", lambda *_: pytest.fail("asked Slack"))
    say(weave, lead, slack_member=None)
    draft_project(db_session, lead)

    row = only(db_session, admin, weave)

    assert row.state == drafts.UNKNOWN
    assert [item.title for item in row.members[0].items] == ["Slack: not checked"]


def test_the_slack_check_uses_the_directorys_id_not_the_stored_one(db_session, lead: Actor, weave) -> None:
    say(weave, lead, slack_member=None, slack_id="UNEW")
    slack = FakeSlackClient()
    slack.set_user_info(lead.user.slack_user_id, is_restricted=True)  # their old account
    project = draft_project(db_session, lead)

    checklist = drafts.member_checklist(
        db_session,
        slack,
        weave.get_user(lead.user.weave_sub, fresh=True),
        lead.user,
        project,
        project.current_revision,
    )

    assert checklist.item("slack").done
    assert lead.user.slack_user_id == "U100"


def test_a_slack_account_krater_hasnt_stored_yet_is_not_checked(db_session, admin: Actor, make_actor, weave) -> None:
    member = make_actor(groups=frozenset({GROUP_MEMBER}))
    say(weave, member, slack_id="UNEW", slack_member=None)
    draft_project(db_session, member)

    assert only(db_session, admin, weave).state == drafts.UNKNOWN


def test_no_slack_account_blocks_without_asking(db_session, admin: Actor, make_actor, weave) -> None:
    member = make_actor(groups=frozenset({GROUP_MEMBER}))  # Weave gives no Slack id and no answer
    say(weave, member, demographics_answered=True)
    draft_project(db_session, member)

    assert only(db_session, admin, weave).state == drafts.BLOCKED


def test_someone_weave_no_longer_lists_cant_submit(db_session, admin: Actor, lead: Actor, weave) -> None:
    draft_project(db_session, lead)
    weave.remove_user(lead.user.weave_sub)

    row = only(db_session, admin, weave)

    assert row.state == drafts.BLOCKED
    assert row.members[0].gone
    assert row.members[0].name == lead.user.weave_sub


def test_one_member_weave_cant_answer_about_doesnt_hide_the_others(
    db_session, admin: Actor, lead: Actor, builder: Actor, weave, monkeypatch
) -> None:
    lookup, asked = weave.get_user, []

    def get_user(sub: str, *, fresh: bool = False):
        asked.append(sub)
        if sub == lead.user.weave_sub:
            raise WeaveUnavailableError("a malformed record")
        return lookup(sub, fresh=fresh)

    monkeypatch.setattr(weave, "get_user", get_user)
    for days in (30, 20, 10):  # more of the failing member's than a down Weave gets
        draft_project(db_session, lead).current_revision.edited_at = NOW - timedelta(days=days)
    draft_project(db_session, lead).current_revision.edited_at = NOW - timedelta(days=5)
    draft_project(db_session, builder).current_revision.edited_at = NOW
    db_session.flush()

    found = drafts.overview(db_session, admin, weave)

    assert found.weave_failed
    assert [row.state for row in found.rows] == [drafts.UNKNOWN] * 4 + [drafts.READY]
    assert found.rows[-1].members[0].name == "Bea Builder"
    assert asked == [lead.user.weave_sub, builder.user.weave_sub]


def test_a_down_weave_is_asked_three_times_and_the_list_still_shows(db_session, admin: Actor, make_actor) -> None:
    asked = []

    class Down:
        def get_user(self, sub: str, *, fresh: bool = False):
            asked.append(sub)
            raise WeaveUnavailableError("down")

    for n in range(5):
        member = make_actor(groups=frozenset({GROUP_MEMBER}))
        draft_project(db_session, member, **({"summary": ""} if n == 0 else {}))

    found = drafts.overview(db_session, admin, Down())

    assert found.weave_failed
    assert len(asked) == drafts.WEAVE_FAILURES == 3
    assert sorted(row.state for row in found.rows) == [drafts.BLOCKED] + [drafts.UNKNOWN] * 4
    assert all(member.name == member.user.weave_sub for row in found.rows for member in row.members)


def test_the_repository_shows_the_last_clear_answer_for_this_link(db_session, admin: Actor, lead: Actor, weave) -> None:
    project = draft_project(db_session, lead, repo_url=REPO)
    draft = project.current_revision

    row = only(db_session, admin, weave)
    assert (row.repository.state, row.repository_checked_at, row.state) == ("unknown", None, drafts.READY)

    assert repo_access.remember(draft, REPO, Access(NEEDS_ACCESS, "pwlbot"), now=NOW)
    row = only(db_session, admin, weave)
    assert (row.repository.state, row.repository_checked_at, row.state) == ("todo", NOW, drafts.BLOCKED)

    # "Couldn't ask" says nothing new: the last clear answer stays.
    assert not repo_access.remember(draft, REPO, Access(NOT_CHECKED), now=NOW + timedelta(days=1))
    assert only(db_session, admin, weave).repository_checked_at == NOW

    assert repo_access.remember(draft, REPO, Access(READABLE), now=NOW + timedelta(days=2))
    assert only(db_session, admin, weave).state == drafts.READY

    projects.update_draft(db_session, lead, project=project, repo_url="https://github.com/someone/other")
    assert only(db_session, admin, weave).repository_checked_at is None


def test_listing_stores_nothing_about_a_member(db_session, admin: Actor, lead: Actor, weave) -> None:
    draft_project(db_session, lead)
    db_session.flush()
    say(weave, lead, slack_id="UNEW")

    drafts.overview(db_session, admin, weave)

    assert not db_session.dirty
    assert lead.user.slack_user_id == "U100"


def test_the_list_comes_in_pages(db_session, admin: Actor, lead: Actor, weave, monkeypatch) -> None:
    monkeypatch.setattr(drafts, "PAGE_SIZE", 2)
    for days in (1, 2, 3, 4, 5):
        draft_project(db_session, lead, title=f"{days} days").current_revision.edited_at = NOW - timedelta(days=days)
    db_session.flush()

    def titles(page: int) -> list[str]:
        found = drafts.overview(db_session, admin, weave, page=page)
        assert (found.total, found.pages) == (5, 3)
        return [row.project.title for row in found.rows]

    assert [titles(1), titles(2), titles(3)] == [["5 days", "4 days"], ["3 days", "2 days"], ["1 days"]]
    assert (titles(0), titles(99)) == (titles(1), titles(3))


def test_a_page_asks_weave_about_a_limited_number_of_members(
    db_session, admin: Actor, make_actor, weave, monkeypatch
) -> None:
    monkeypatch.setattr(drafts, "WEAVE_LOOKUPS", 2)
    lookup, asked = weave.get_user, []
    monkeypatch.setattr(weave, "get_user", lambda sub, **kw: asked.append(sub) or lookup(sub, **kw))
    for _ in range(4):
        draft_project(db_session, make_actor(groups=frozenset({GROUP_MEMBER})))

    found = drafts.overview(db_session, admin, weave)

    assert len(asked) == 2
    assert found.capped
    assert not found.weave_failed
    assert [row.members[0].checklist is None for row in found.rows] == [False, False, True, True]


def count_queries(session: Session, call) -> int:
    """How many statements `call` sends, with nothing loaded before it."""
    session.flush()
    session.expire_all()
    count = []
    listen = (session.connection(), "before_cursor_execute", lambda *args: count.append(args[2]))
    sa.event.listen(*listen)
    try:
        call()
    finally:
        sa.event.remove(*listen)
    return len(count)


def test_more_drafts_take_no_more_queries(db_session, admin: Actor, lead: Actor, builder: Actor, weave) -> None:
    def queries() -> int:
        return count_queries(db_session, lambda: drafts.overview(db_session, admin, weave))

    draft_project(db_session, lead)
    draft_project(db_session, builder)
    before = queries()
    for _ in range(4):
        draft_project(db_session, lead)
        draft_project(db_session, builder)

    assert queries() == before
