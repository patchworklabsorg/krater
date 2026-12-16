"""Reviewers editing a submitted application (`krater.services.application_edits`, docs/SPEC.md "Reviewer edits")."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, Project, QuiltOutbox, ReviewDecision, ReviewSource, StashArchive
from krater.services import application_edits, projects
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.weave import StubWeaveClient
from tests.factories import new_project
from tests.services.conftest import add_to_team


def _submitted(db_session: Session, member: Actor) -> Project:
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=10_000)
    return projects.submit(db_session, member, project=project, criteria_read=True)


def _decide(db_session, reviewer, project, weave, decision=ReviewDecision.APPROVE, reason=None) -> Project:
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=decision,
        reason=reason,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(project)
    return project


def _posted(project: Project, revision, **changes) -> dict:
    return {**application_edits.values_of(project, revision), **changes}


def _edit(db_session, actor, project, *, reason="Fixing a typo.", **changes) -> application_edits.Edited:
    revision = application_edits.target_revision(db_session, project)
    return application_edits.edit(
        db_session, actor, project, posted=_posted(project, revision, **changes), reason=reason
    )


def _events(db_session: Session) -> list[AuditEvent]:
    return list(
        db_session.scalars(
            sa.select(AuditEvent)
            .where(AuditEvent.action == application_edits.AUDIT_EDIT)
            .order_by(AuditEvent.created_at)
        )
    )


def test_a_reviewer_edits_the_application_in_review_and_it_is_audited(db_session, member, reviewer) -> None:
    project = _submitted(db_session, member)
    revision = project.current_revision

    edited = _edit(db_session, reviewer, project, write_up="A rover that maps caves.", reason="Clearer for funders.")

    assert edited.revision is revision
    assert edited.fields == ("write_up",)
    assert revision.write_up == "A rover that maps caves."
    assert revision.submitted_at is not None  # still the submitted revision, edited in place
    [event] = _events(db_session)
    assert event.actor_id == reviewer.user.id
    assert event.reason == "Clearer for funders."
    assert event.payload["revision_number"] == revision.number
    assert event.payload["changes"] == {"write_up": {"before": "A rover.", "after": "A rover that maps caves."}}


def test_an_admin_edits_the_approved_application_while_it_awaits_a_funder(
    db_session, member, reviewer, admin, weave
) -> None:
    project = _decide(db_session, reviewer, _submitted(db_session, member), weave)
    approved = project.approved_revision

    edited = _edit(db_session, admin, project, compute_use="Fine-tuning a small mapping model, weekly.")

    assert edited.revision is approved  # what the funder packet reads
    assert approved.compute_use == "Fine-tuning a small mapping model, weekly."


def test_the_approved_application_is_edited_while_a_rejected_amendment_is_current(
    db_session, member, reviewer, weave
) -> None:
    project = _decide(db_session, reviewer, _submitted(db_session, member), weave)
    approved = project.approved_revision
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, budget_requested_cents=20_000, criteria_read=True)
    projects.submit(db_session, member, project=project, criteria_read=True)
    project = _decide(db_session, reviewer, project, weave, ReviewDecision.REJECT, "Not yet.")

    assert application_edits.target_revision(db_session, project) is approved


def test_an_amendment_in_review_is_the_one_edited(db_session, member, reviewer, weave) -> None:
    project = _decide(db_session, reviewer, _submitted(db_session, member), weave)
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, budget_requested_cents=20_000, criteria_read=True)
    projects.submit(db_session, member, project=project, criteria_read=True)

    assert application_edits.target_revision(db_session, project) is project.current_revision


def test_the_teams_open_draft_takes_the_fix_where_they_havent_changed_the_answer(
    db_session, member, reviewer, weave
) -> None:
    project = _decide(
        db_session, reviewer, _submitted(db_session, member), weave, ReviewDecision.REJECT, "More detail."
    )
    rejected = application_edits.target_revision(db_session, project)
    draft = project.current_revision
    assert draft.submitted_at is None and rejected is not draft
    projects.update_draft(db_session, member, project=project, write_up="A rover, with more detail.")

    edited = _edit(
        db_session, reviewer, project, write_up="A rover (fixed).", training_data="Our own cave scans, 40 GB."
    )

    assert edited.revision is rejected
    assert edited.draft_fields == ("training_data",)
    assert draft.write_up == "A rover, with more detail."  # theirs: kept
    assert draft.training_data == "Our own cave scans, 40 GB."


def test_a_title_change_goes_to_quilt_and_new_links_to_stash(db_session, member, reviewer) -> None:
    project = _submitted(db_session, member)
    before = db_session.scalar(sa.select(sa.func.count()).select_from(QuiltOutbox))

    _edit(db_session, reviewer, project, title="Cave Rover", links=["https://example.org/paper"])

    assert project.title == "Cave Rover"
    assert db_session.scalar(sa.select(sa.func.count()).select_from(QuiltOutbox)) > before
    urls = set(db_session.scalars(sa.select(StashArchive.url).where(StashArchive.project_id == project.id)))
    assert "https://example.org/paper" in urls


def test_nothing_changed_writes_nothing_and_needs_no_reason(db_session, member, reviewer) -> None:
    project = _submitted(db_session, member)

    edited = _edit(db_session, reviewer, project, reason="")

    assert edited.fields == ()
    assert _events(db_session) == []


def test_a_change_needs_a_reason(db_session, member, reviewer) -> None:
    project = _submitted(db_session, member)

    with pytest.raises(ValidationFailed) as excinfo:
        _edit(db_session, reviewer, project, summary="A rover.", reason="  ")

    assert set(excinfo.value.errors) == {"reason"}


def test_the_answers_are_checked_like_the_teams_form(db_session, member, reviewer) -> None:
    project = _submitted(db_session, member)

    with pytest.raises(ValidationFailed) as excinfo:
        _edit(
            db_session,
            reviewer,
            project,
            title="",
            summary="x" * 301,
            write_up="word " * 501,
            affiliation="maybe",
            repo_url="javascript:alert(1)",
            links=["ftp://nope"],
        )

    assert set(excinfo.value.errors) == {"title", "summary", "write_up", "affiliation", "repo_url", "links"}


def test_unticking_open_source_clears_what_stops_it(db_session, member, reviewer) -> None:
    project = new_project(
        db_session,
        member,
        title="Rover",
        write_up="A rover.",
        budget_requested_cents=10_000,
        open_source_blocked=True,
        open_source_obstacles="The contest's rules.",
    )
    projects.submit(db_session, member, project=project, criteria_read=True)

    _edit(db_session, reviewer, project, open_source_blocked=False)

    assert project.current_revision.open_source_obstacles == ""


def test_the_budget_isnt_editable_here(db_session, member, reviewer) -> None:
    project = _submitted(db_session, member)
    revision = project.current_revision
    posted = {**_posted(project, revision), "budget_requested_cents": 1}

    application_edits.edit(db_session, reviewer, project, posted=posted, reason="Trying.")

    assert revision.budget_requested_cents == 10_000


def test_the_team_and_members_cant_use_it(db_session, member, reviewer, make_actor) -> None:
    project = _submitted(db_session, member)
    add_to_team(db_session, project, reviewer)

    for actor in (member, reviewer):  # the lead, and a reviewer who is on the team
        assert not application_edits.can_edit(actor, project)
        with pytest.raises(NotAllowed):
            _edit(db_session, actor, project, write_up="Mine.")


def test_nothing_to_edit_before_a_submission(db_session, member, reviewer) -> None:
    project = new_project(db_session, member, title="Rover")

    assert application_edits.target_revision(db_session, project) is None
    with pytest.raises(InvalidState):
        application_edits.edit(
            db_session,
            reviewer,
            project,
            posted={**application_edits.values_of(project, project.current_revision), "write_up": "New."},
            reason="Why not.",
        )


def test_the_edits_are_listed_by_revision(db_session, member, reviewer, weave: StubWeaveClient) -> None:
    project = _submitted(db_session, member)
    _edit(db_session, reviewer, project, summary="A rover for caves.", experience="We build robots.")

    [record] = application_edits.edits_by_revision(db_session, project)[str(project.current_revision.id)]

    assert record.actor_id == reviewer.user.id
    assert record.labels == ["One-sentence summary", "Who they are and their experience"]
    assert record.reason == "Fixing a typo."


def test_answers_stored_as_a_browser_sent_them_arent_changed_by_saving_them_back(db_session, member, reviewer) -> None:
    project = new_project(
        db_session, member, title="T" * 210, write_up="A rover.\r\nIt maps caves.  ", budget_requested_cents=10_000
    )
    projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision

    edited = _edit(db_session, reviewer, project, write_up="A rover.\nIt maps caves.", compute_use="Fine-tuning.")

    assert edited.fields == ("compute_use",)  # the long title and the CRLF write-up don't block or count
    assert revision.write_up == "A rover.\r\nIt maps caves.  "


def test_a_fix_made_during_a_top_up_review_survives_its_rejection(db_session, member, reviewer, weave) -> None:
    from krater.services import project_updates

    project = _decide(db_session, reviewer, _submitted(db_session, member), weave)
    approved = project.approved_revision
    project_updates.request_topup(
        db_session, member, project=project, amount_cents=5_000, reason="More scans.", criteria_read=True
    )
    topup = project.current_revision

    edited = _edit(db_session, reviewer, project, training_data="Our own cave scans, 40 GB.")
    project = _decide(db_session, reviewer, project, weave, ReviewDecision.REJECT, "Not yet.")

    assert edited.revision is topup and edited.approved_fields == ("training_data",)
    assert project.approved_revision is approved
    assert approved.training_data == "Our own cave scans, 40 GB."


def test_the_funder_packet_shows_the_edited_answers(db_session, member, reviewer, admin, weave) -> None:
    from krater.services import funder_packet

    project = _decide(db_session, reviewer, _submitted(db_session, member), weave)
    _edit(db_session, reviewer, project, compute_use="Fine-tuning a small mapping model, weekly.")

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.compute_use == "Fine-tuning a small mapping model, weekly."
