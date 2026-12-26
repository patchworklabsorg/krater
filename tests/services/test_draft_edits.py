"""Editing and discarding drafts (`projects.update_draft`, `projects.discard_draft`): nobody's change is lost or slips
into what reviewers already have."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import DraftReminder, ProjectRevision, ProjectStatus, ReviewDecision, ReviewSource, RevisionKind
from krater.services import projects
from krater.services.actor import Actor
from krater.services.errors import DraftChanged, InvalidState, NotAllowed
from tests.factories import approved_project, draft_project, submitted_project


def test_a_save_after_a_teammates_save_is_refused(db_session: Session, member: Actor) -> None:
    project = draft_project(db_session, member)
    loaded = projects.draft_version(project, project.current_revision)
    projects.update_draft(db_session, member, project=project, summary="Theirs", expected_version=loaded)

    with pytest.raises(DraftChanged):
        projects.update_draft(db_session, member, project=project, summary="Mine", expected_version=loaded)

    assert project.current_revision.summary == "Theirs"


@pytest.mark.parametrize("change", [{"title": "New"}, {"repo_url": "https://github.com/x/y"}, {"write_up": "New"}])
def test_any_change_to_the_form_changes_the_version(db_session: Session, member: Actor, change: dict) -> None:
    project = draft_project(db_session, member)
    before = projects.draft_version(project, project.current_revision)
    projects.update_draft(db_session, member, project=project, **change)
    assert projects.draft_version(project, project.current_revision) != before


def test_saving_the_same_answers_keeps_the_version(db_session: Session, member: Actor) -> None:
    project = draft_project(db_session, member)
    before = projects.draft_version(project, project.current_revision)
    projects.update_draft(db_session, member, project=project, title=project.title)
    assert projects.draft_version(project, project.current_revision) == before


def test_a_save_sees_a_submit_made_since_the_page_was_read(db_session: Session, member: Actor) -> None:
    """The draft as another request left it counts, not the one this session has in memory."""
    project = draft_project(db_session, member)
    draft = project.current_revision
    db_session.execute(
        sa.update(ProjectRevision)
        .where(ProjectRevision.id == draft.id)
        .values(submitted_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )
    assert draft.submitted_at is None  # still what this session read

    with pytest.raises(InvalidState):
        projects.update_draft(db_session, member, project=project, write_up="Changed under the reviewers")


def test_an_amendment_submitted_meanwhile_is_not_submitted_again_or_discarded(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    """Its project stays approved, so only the revision itself says that it was submitted (a double click, or a
    teammate's submit)."""
    project = approved_project(db_session, weave, reviewer, member)
    draft = projects.start_amendment(db_session, member, project=project)
    db_session.execute(
        sa.update(ProjectRevision)
        .where(ProjectRevision.id == draft.id)
        .values(submitted_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )
    assert draft.submitted_at is None  # still what this session read

    with pytest.raises(InvalidState, match="no draft to submit"):
        projects.submit(db_session, member, project=project, criteria_read=True)
    db_session.execute(sa.select(ProjectRevision.id))
    with pytest.raises(InvalidState, match="no draft to discard"):
        projects.discard_draft(db_session, member, project=project)


@pytest.mark.parametrize("start", [projects.start_amendment, projects.start_completion])
def test_discarding_a_draft_puts_the_project_back(
    db_session: Session, member: Actor, reviewer: Actor, weave, start
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    before = project.current_revision
    start(db_session, member, project=project)

    assert projects.discard_draft(db_session, member, project=project) == []

    assert project.current_revision is before
    assert project.status is ProjectStatus.APPROVED
    assert [revision.id for revision in project.revisions] == [before.id]
    # And what the forgotten draft blocked works again.
    assert projects.start_completion(db_session, member, project=project).kind is RevisionKind.COMPLETION


def test_discarding_names_the_drafts_images(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    draft = projects.start_completion(db_session, member, project=project)
    draft.screenshot_keys, draft.image_keys = ["primary"], ["inline"]
    db_session.flush()
    assert projects.discard_draft(db_session, member, project=project) == ["primary", "inline"]


def test_a_draft_its_team_was_reminded_of_can_be_discarded(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    draft = projects.start_amendment(db_session, member, project=project)
    db_session.add(DraftReminder(project_id=project.id, revision_id=draft.id, number=1))
    db_session.flush()

    projects.discard_draft(db_session, member, project=project)

    assert db_session.scalars(sa.select(DraftReminder)).all() == []


def test_only_an_approved_projects_draft_can_be_discarded(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    with pytest.raises(InvalidState):
        projects.discard_draft(db_session, member, project=draft_project(db_session, member))
    with pytest.raises(InvalidState):
        projects.discard_draft(db_session, member, project=submitted_project(db_session, member))
    with pytest.raises(InvalidState):  # no draft at all
        projects.discard_draft(db_session, member, project=approved_project(db_session, weave, reviewer, member))


def test_a_rejected_completions_draft_cant_be_discarded(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    projects.start_completion(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, write_up="Done.")
    projects.submit_completion(db_session, member, project=project)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        source=ReviewSource.WEB,
        reason="Say more.",
        weave_client=weave,
    )
    with pytest.raises(InvalidState):
        projects.discard_draft(db_session, member, project=project)


def test_only_the_team_discards_its_draft(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    projects.start_amendment(db_session, member, project=project)
    with pytest.raises(NotAllowed):
        projects.discard_draft(db_session, reviewer, project=project)


def test_completion_waits_for_an_amendment_in_review(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    projects.start_amendment(db_session, member, project=project)
    projects.submit(db_session, member, project=project, criteria_read=True)
    with pytest.raises(InvalidState, match="in review"):
        projects.start_completion(db_session, member, project=project)
