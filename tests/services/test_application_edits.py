"""An admin's changes to a team's answers, and the change log (`krater.services.application_edits`)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, StashArchive
from krater.services import application_edits, compute_requests, projects
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, Actor
from krater.services.compute_requests import AskChange
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from tests.factories import approved_project, draft_project, submitted_project
from tests.services.conftest import add_to_team


def _events(db_session: Session) -> list[AuditEvent]:
    return list(
        db_session.scalars(
            sa.select(AuditEvent)
            .where(AuditEvent.action == application_edits.AUDIT_EDIT)
            .order_by(AuditEvent.created_at)
        )
    )


def test_an_admin_changes_answers_in_place_and_the_old_ones_are_kept_in_the_audit(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    revision = project.approved_revision

    changed = application_edits.edit_answers(
        db_session,
        admin,
        project,
        answers={"summary": "A rover that maps caves for OSPool.", "compute_use": "Training.\r\nThen tuning."},
        reason="  The partner asked for a clearer summary.  ",
    )

    assert changed == ["summary", "compute_use"]
    assert revision.summary == "A rover that maps caves for OSPool."
    assert revision.compute_use == "Training.\nThen tuning."
    [event] = _events(db_session)
    assert event.actor_id == admin.user.id
    assert event.reason == "The partner asked for a clearer summary."
    assert event.payload["changes"]["summary"] == {
        "old": "A small rover that maps caves.",
        "new": "A rover that maps caves for OSPool.",
    }


def test_an_answer_sent_back_unchanged_is_not_a_change(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)
    revision = project.current_revision

    changed = application_edits.edit_answers(
        db_session,
        admin,
        project,
        answers={"summary": revision.summary, "experience": f"  {revision.experience}\r\n", "links": []},
        reason="Nothing really.",
    )

    assert changed == []
    assert _events(db_session) == []


def test_a_change_needs_a_reason(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        application_edits.edit_answers(db_session, admin, project, answers={"summary": "New."}, reason=" ")

    assert set(caught.value.errors) == {"reason"}


@pytest.mark.parametrize(
    ("answers", "field"),
    [
        ({"summary": "x" * 301}, "summary"),
        ({"write_up": "word " * 501}, "write_up"),
        ({"affiliation": "club"}, "affiliation"),
        ({"links": ["not a link"]}, "links"),
    ],
)
def test_the_team_forms_rules_apply(
    db_session: Session, admin: Actor, member: Actor, answers: dict, field: str
) -> None:
    project = submitted_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        application_edits.edit_answers(db_session, admin, project, answers=answers, reason="Partner ask.")

    assert set(caught.value.errors) == {field}


def test_turning_off_the_open_source_answer_clears_what_stops_it(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = submitted_project(db_session, member, open_source_blocked=True, open_source_obstacles="A contest rule.")

    application_edits.edit_answers(
        db_session, admin, project, answers={"open_source_blocked": False}, reason="The contest allows it now."
    )

    revision = project.current_revision
    assert (revision.open_source_blocked, revision.open_source_obstacles) == (False, "")


def test_a_new_link_on_a_submitted_revision_is_archived(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)

    application_edits.edit_answers(
        db_session, admin, project, answers={"links": ["https://example.com/slides"]}, reason="Partner ask."
    )

    urls = db_session.scalars(sa.select(StashArchive.url).where(StashArchive.project_id == project.id))
    assert "https://example.com/slides" in set(urls)


def test_only_an_admin_off_the_team_may_change_answers(
    db_session: Session, reviewer: Actor, member: Actor, make_actor
) -> None:
    project = submitted_project(db_session, member)
    teammate = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))
    add_to_team(db_session, project, teammate)

    for actor in (reviewer, member, teammate):
        assert not application_edits.can_edit(actor, project)
        with pytest.raises(NotAllowed):
            application_edits.edit_answers(db_session, actor, project, answers={"summary": "Mine."}, reason="x")


def test_the_change_log_lists_answer_and_compute_changes_newest_first(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = submitted_project(db_session, member)
    compute_requests.adjust_compute(
        db_session, admin, project, poc=AskChange(hours=40.0), full=AskChange(), reason="Partner hours."
    )
    application_edits.edit_answers(
        db_session,
        admin,
        project,
        answers={"affiliation": "contest", "affiliation_detail": "A science fair.", "write_up": "Line one.\nLine two."},
        reason="Partner text.",
    )
    # One transaction gives both events the same `created_at`: order them as they happened.
    events = _events(db_session)
    events[0].created_at = events[0].created_at.replace(year=events[0].created_at.year + 1)
    db_session.flush()

    newest, oldest = application_edits.change_log(db_session, project)

    assert newest.reason == "Partner text."
    assert newest.actor_sub == admin.user.weave_sub
    labels = {change.label: change for change in newest.changes}
    assert (labels["Contest or professor"].old, labels["Contest or professor"].new) == ("Neither", "A contest")
    assert labels[application_edits.FIELDS["write_up"]].long
    [compute] = oldest.changes
    assert (compute.label, compute.old, compute.new) == (
        "Proof-of-concept compute",
        "1× RTX4090 for 10 hours",
        "1× RTX4090 for 40 hours",
    )


def test_a_draft_the_team_may_be_editing_is_not_changed(db_session: Session, admin: Actor, member: Actor) -> None:
    project = draft_project(db_session, member)

    assert not application_edits.can_edit(admin, project)
    with pytest.raises(InvalidState):
        application_edits.edit_answers(db_session, admin, project, answers={"summary": "New."}, reason="Partner.")


@pytest.mark.parametrize(
    ("fields", "answers", "field"),
    [
        ({}, {"compute_use": "   "}, "compute_use"),
        ({}, {"affiliation": "contest", "affiliation_detail": ""}, "affiliation_detail"),
        ({}, {"open_source_blocked": True, "open_source_obstacles": ""}, "open_source_obstacles"),
    ],
)
def test_an_answer_the_team_must_give_cannot_be_emptied(
    db_session: Session, admin: Actor, member: Actor, fields: dict, answers: dict, field: str
) -> None:
    project = submitted_project(db_session, member, **fields)

    with pytest.raises(ValidationFailed) as caught:
        application_edits.edit_answers(db_session, admin, project, answers=answers, reason="Partner ask.")

    assert set(caught.value.errors) == {field}


def test_an_open_amendment_gets_the_change_unless_the_team_changed_that_answer(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    amendment = projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, training_data="Our own scans, and a public set.")

    application_edits.edit_answers(
        db_session,
        admin,
        project,
        answers={"compute_use": "Training, then tuning.", "training_data": "Scans only."},
        reason="Partner ask.",
    )

    assert amendment.compute_use == "Training, then tuning."
    assert amendment.training_data == "Our own scans, and a public set."


def test_an_old_answer_that_breaks_a_rule_does_not_block_an_unrelated_change(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = submitted_project(db_session, member)
    # A revision from before the team had to name the contest.
    project.current_revision.affiliation = "contest"
    project.current_revision.affiliation_detail = ""
    db_session.flush()

    assert application_edits.edit_answers(
        db_session, admin, project, answers={"summary": "A clearer summary."}, reason="Partner ask."
    ) == ["summary"]
