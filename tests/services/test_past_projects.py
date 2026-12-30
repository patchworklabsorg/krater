"""Projects from before Krater: who may add, change, submit and publish one, and what it must hold."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, GalleryMinorNames, PastProject, User
from krater.services import past_projects, slack_notify
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.past_projects import Content
from krater.slack import FakeSlackClient
from krater.weave import StubWeaveClient
from tests.web.conftest import actor_for

WEAVE = StubWeaveClient()
FULL = Content(
    title="Ice drill",
    summary="A drill for Europa.",
    write_up="We built it.",
    credit_names=("Sam Past",),
    names_confirmed=True,
)


def make_user(session: Session, sub: str, *roles: str) -> User:
    user = User(weave_sub=sub, roles_cached=["ganymede:member", *roles])
    session.add(user)
    session.flush()
    return user


@pytest.fixture
def admin(db_session: Session):
    return actor_for(make_user(db_session, "PWLADMINONE", "ganymede:admin"))


@pytest.fixture
def member(db_session: Session):
    return actor_for(make_user(db_session, "PWLMEMBERONE"))


@pytest.fixture
def other(db_session: Session):
    return actor_for(make_user(db_session, "PWLMEMBERTWO"))


def _save(session, actor, past, new=FULL, **kwargs) -> PastProject:
    return past_projects.save(session, actor, past=past, new=new, weave_client=WEAVE, **kwargs)


def _invited_draft(session, admin, member) -> PastProject:
    past_projects.invite(session, admin, sub=member.user.weave_sub.lower(), weave_client=WEAVE)
    return past_projects.create(session, member, title="Ice drill")


def _actions(session) -> list[str]:
    return list(session.scalars(sa.select(AuditEvent.action).order_by(AuditEvent.created_at)))


def test_only_an_invited_member_may_add_one(db_session, admin, member, other) -> None:
    with pytest.raises(NotAllowed):
        past_projects.create(db_session, member, title="Ice drill")

    past = _invited_draft(db_session, admin, member)

    assert past.credit_subs == ["PWLMEMBERONE"]  # their own entry starts by crediting them
    with pytest.raises(NotAllowed):
        past_projects.create(db_session, other, title="Not invited")


def test_only_admins_invite_and_only_known_members(db_session, admin, member) -> None:
    with pytest.raises(NotAllowed):
        past_projects.invite(db_session, member, sub="PWLMEMBERTWO", weave_client=WEAVE)
    for sub, said in (("", "Give their"), ("PWLNOBODY", "No Patchwork member"), ("a@b.org", "email")):
        with pytest.raises(ValidationFailed) as caught:
            past_projects.invite(db_session, admin, sub=sub, weave_client=WEAVE)
        assert said in caught.value.errors["patchwork_id"]
    past_projects.invite(db_session, admin, sub="PWLMEMBERTWO", weave_client=WEAVE)
    with pytest.raises(ValidationFailed, match="already"):
        past_projects.invite(db_session, admin, sub="PWLMEMBERTWO", weave_client=WEAVE)


def test_a_withdrawn_invitation_stops_submitting_but_keeps_the_draft(db_session, admin, member) -> None:
    past = _invited_draft(db_session, admin, member)
    [invite] = past_projects.invites(db_session, admin)

    past_projects.withdraw_invite(db_session, admin, invite_id=invite.id)

    _save(db_session, member, past)
    with pytest.raises(NotAllowed):
        _save(db_session, member, past, submit=True)


def test_submit_send_back_submit_publish(db_session, admin, member) -> None:
    past = _invited_draft(db_session, admin, member)
    with pytest.raises(NotAllowed):
        _save(db_session, member, past, publish=True)

    _save(db_session, member, past, submit=True)
    assert past_projects.state(past) == "submitted" and past_projects.waiting_count(db_session) == 1
    with pytest.raises(InvalidState):
        _save(db_session, member, past)  # it can't change under the admin who reads it

    with pytest.raises(ValidationFailed):
        past_projects.send_back(db_session, admin, past=past, note=" ")
    past_projects.send_back(db_session, admin, past=past, note="Add a photo.")
    assert past_projects.state(past) == "changes_requested"

    _save(db_session, member, past, submit=True)
    assert past.review_note is None
    past_projects.take_back(db_session, member, past=past)
    assert _actions(db_session).count("past_project_take_back") == 1
    _save(db_session, member, past, submit=True)
    _save(db_session, admin, past, publish=True)

    assert past_projects.state(past) == "published" and past in past_projects.published(db_session)
    with pytest.raises(InvalidState):
        _save(db_session, member, past)
    with pytest.raises(InvalidState):
        past_projects.delete(db_session, member, past=past)
    past_projects.unpublish(db_session, admin, past=past)
    assert past_projects.state(past) == "draft"
    assert {"past_project_submit", "past_project_send_back", "past_project_publish", "past_project_unpublish"} <= set(
        _actions(db_session)
    )


def test_a_draft_may_be_half_written_but_a_submission_may_not(db_session, admin, member) -> None:
    past = _invited_draft(db_session, admin, member)
    empty = Content(title="Ice drill")

    _save(db_session, member, past, empty)
    with pytest.raises(ValidationFailed) as caught:
        _save(db_session, member, past, empty, submit=True)
    assert set(caught.value.errors) == {"summary", "write_up", "credit_names"}
    # Not even a draft holds a name that nobody has vouched for.
    with pytest.raises(ValidationFailed) as caught:
        _save(db_session, member, past, replace(empty, credit_names=("Sam Past",)))
    assert set(caught.value.errors) == {"names_confirmed"}
    with pytest.raises(ValidationFailed) as caught:
        _save(db_session, member, past, replace(FULL, credit_names=()), submit=True)
    assert set(caught.value.errors) == {"credit_names"}


def test_every_problem_is_named_at_once(db_session, admin) -> None:
    past = past_projects.create(db_session, admin, title="Ice drill")
    bad = Content(
        title=" ",
        summary="x" * 301,
        demo_url="javascript:alert(1)",
        repo_url="github.com/x",
        finished_on=date(2999, 1, 1),
        credit_subs=("PWLNOBODY",),
        credit_names=("sam@example.org",),
    )

    with pytest.raises(ValidationFailed) as caught:
        _save(db_session, admin, past, bad)

    assert set(caught.value.errors) == {
        "title",
        "summary",
        "demo_url",
        "repo_url",
        "finished_on",
        "credit_subs",
        "credit_names",
        "names_confirmed",
    }


def test_someone_elses_change_is_not_undone(db_session, admin, member) -> None:
    past = _invited_draft(db_session, admin, member)
    seen = past_projects.version(past)
    _save(db_session, admin, past, expected_version=seen)

    with pytest.raises(InvalidState, match="Someone else"):
        _save(db_session, member, past, replace(FULL, title="Mine"), expected_version=seen)


def test_nobody_else_sees_an_entry(db_session, admin, member, other) -> None:
    past = _invited_draft(db_session, admin, member)

    assert past_projects.get(db_session, admin, past.id) is past
    with pytest.raises(NotFound):
        past_projects.get(db_session, other, past.id)
    with pytest.raises(NotAllowed):
        past_projects.list_all(db_session, member)


def test_members_under_18_are_named_as_the_gallery_setting_says(db_session, admin) -> None:
    past = past_projects.create(db_session, admin, title="Ice drill")
    _save(db_session, admin, past, replace(FULL, credit_subs=("pwlminorone", "PWLMEMBERONE")))

    shown, unnamed = past_projects.credited(db_session, WEAVE, past, minors=GalleryMinorNames.HIDDEN)

    assert (shown, unnamed) == (["Mia Member", "Sam Past"], 1)


def test_a_member_has_a_limit_of_unpublished_entries(db_session, admin, member, monkeypatch) -> None:
    monkeypatch.setattr(past_projects, "MAX_DRAFTS", 1)
    _invited_draft(db_session, admin, member)

    with pytest.raises(ValidationFailed, match="published"):
        past_projects.create(db_session, member, title="Another")


def test_slack_tells_the_admins_and_the_member(db_session, admin, member) -> None:
    slack = FakeSlackClient()

    def tell(kind, target_id) -> list[tuple[str, str]]:
        slack.messages.clear()
        slack_notify.past_project_message(
            db_session, slack, WEAVE, kind=kind, target_id=target_id, admin_channel_id="CALERTS"
        )
        return [(channel, message["text"]) for (channel, _), message in slack.messages.items()]

    past = _invited_draft(db_session, admin, member)
    [invite] = past_projects.invites(db_session, admin)
    their_slack = WEAVE.get_user("PWLMEMBERONE").slack_id
    [(to, text)] = tell("invited", invite.id)
    assert to == their_slack and "/past-projects" in text
    assert tell("submitted", past.id) == []  # it isn't: nothing to say

    _save(db_session, member, past, submit=True)
    [(to, text)] = tell("submitted", past.id)
    assert to == "CALERTS" and "Ice drill" in text
    past_projects.send_back(db_session, admin, past=past, note="Add <a> photo.")
    [(to, text)] = tell("sent_back", past.id)
    assert to == their_slack and "Add &lt;a&gt; photo." in text
    _save(db_session, admin, past, publish=True)
    [(to, text)] = tell("published", past.id)
    assert to == their_slack and f"/gallery/{past.id}" in text
