"""Reviewers' notes on a project (`krater.services.reviewer_notes`): who may edit them, and the audit of each save."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent
from krater.services import reviewer_notes
from krater.services.actor import GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import NotAllowed, ValidationFailed
from tests.factories import new_project
from tests.services.conftest import add_to_team


def _events(db_session: Session) -> list[AuditEvent]:
    return list(
        db_session.scalars(
            sa.select(AuditEvent)
            .where(AuditEvent.action == reviewer_notes.AUDIT_UPDATE)
            .order_by(AuditEvent.created_at)
        )
    )


def test_a_reviewer_saves_both_notes_and_the_save_is_audited(
    db_session: Session, reviewer: Actor, member: Actor
) -> None:
    project = new_project(db_session, member)

    changed = reviewer_notes.update(
        db_session, reviewer, project, internal="  Strong team.\r\nCheck the budget.  ", ospool="Ready for OSPool."
    )

    assert changed
    assert project.reviewer_notes == "Strong team.\nCheck the budget."
    assert project.ospool_notes == "Ready for OSPool."
    [event] = _events(db_session)
    assert event.actor_id == reviewer.user.id
    assert event.project_id == project.id
    assert event.payload == {"reviewer_notes": "Strong team.\nCheck the budget.", "ospool_notes": "Ready for OSPool."}


def test_only_what_changed_is_audited_and_an_unchanged_save_writes_nothing(
    db_session: Session, reviewer: Actor, admin: Actor, member: Actor
) -> None:
    project = new_project(db_session, member)
    reviewer_notes.update(db_session, reviewer, project, internal="First.", ospool="")

    assert reviewer_notes.update(db_session, admin, project, internal="First.", ospool="For OSPool.")
    assert not reviewer_notes.update(db_session, admin, project, internal="First.", ospool="For OSPool.")

    payloads = [event.payload for event in _events(db_session)]
    # In any order: one transaction can give both the same time.
    assert (
        len(payloads) == 2 and {"reviewer_notes": "First."} in payloads and {"ospool_notes": "For OSPool."} in payloads
    )


def test_a_member_may_not_edit_the_notes(db_session: Session, member: Actor, make_actor) -> None:
    project = new_project(db_session, member)
    other = make_actor(groups=frozenset({GROUP_MEMBER}))

    assert not reviewer_notes.can_use(other, project)
    assert not reviewer_notes.can_use(member, project)
    with pytest.raises(NotAllowed):
        reviewer_notes.update(db_session, other, project, internal="x", ospool="")


@pytest.mark.parametrize("accepted", [True, False])
def test_a_reviewer_on_or_invited_to_the_team_may_not_see_or_edit_the_notes(
    db_session: Session, member: Actor, make_actor, accepted: bool
) -> None:
    project = new_project(db_session, member)
    teammate = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    add_to_team(db_session, project, teammate, accepted=accepted)

    assert not reviewer_notes.can_use(teammate, project)
    with pytest.raises(NotAllowed):
        reviewer_notes.update(db_session, teammate, project, internal="x", ospool="")


def test_a_reviewer_who_leads_the_project_may_not_edit_its_notes(db_session: Session, reviewer: Actor) -> None:
    project = new_project(db_session, reviewer)

    assert not reviewer_notes.can_use(reviewer, project)


def test_a_note_over_the_limit_is_refused(db_session: Session, reviewer: Actor, member: Actor) -> None:
    project = new_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        reviewer_notes.update(db_session, reviewer, project, internal="ok", ospool="x" * (reviewer_notes.MAX_CHARS + 1))

    assert set(caught.value.errors) == {"ospool_notes"}
    assert project.ospool_notes == ""
