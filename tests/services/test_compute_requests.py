"""An admin's change to the hours a team asked for (`krater.services.compute_requests`): who may make it, which
revision it changes, the reason it needs, and the audit of each change."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, ProjectStatus, ReviewDecision, ReviewSource
from krater.services import compute_requests, funder_packet, projects
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from tests.factories import estimate, new_project
from tests.services.conftest import add_to_team

# `tests.factories.APPLICATION` estimates 10 hours for the proof of concept and 100 for the finished product.
TEAM_HOURS, TEAM_FULL_HOURS = 10.0, 100.0


def _draft(db_session: Session, lead: Actor, **fields):
    return new_project(
        db_session, lead, **{"title": "Rover", "write_up": "A rover.", "budget_requested_cents": 1_000, **fields}
    )


def _submitted(db_session: Session, lead: Actor, **fields):
    return projects.submit(db_session, lead, project=_draft(db_session, lead, **fields), criteria_read=True)


def _approved(db_session: Session, weave, reviewer: Actor, lead: Actor, **fields):
    project = _submitted(db_session, lead, **fields)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED
    return project


def _events(db_session: Session) -> list[AuditEvent]:
    return list(
        db_session.scalars(
            sa.select(AuditEvent)
            .where(AuditEvent.action == compute_requests.AUDIT_ADJUST)
            .order_by(AuditEvent.created_at)
        )
    )


def test_an_admin_changes_both_hours_with_a_reason_and_it_is_audited(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = _submitted(db_session, member)
    revision = project.current_revision

    changed = compute_requests.adjust_hours(
        db_session, admin, project, hours=40.0, full_hours=400.0, reason="  OSPool asked for 40 hours.  "
    )

    assert changed
    assert (revision.hours_adjusted, revision.full_hours_adjusted) == (40.0, 400.0)
    assert (revision.poc_hours, revision.full_hours) == (40.0, 400.0)
    # The team's estimate stays as they made it.
    assert revision.budget_estimate["hours"] == TEAM_HOURS
    assert revision.full_budget_estimate["hours"] == TEAM_FULL_HOURS
    [event] = _events(db_session)
    assert event.actor_id == admin.user.id
    assert event.project_id == project.id
    assert event.reason == "OSPool asked for 40 hours."
    assert event.payload == {
        "revision_id": str(revision.id),
        "old_hours": TEAM_HOURS,
        "new_hours": 40.0,
        "old_full_hours": TEAM_FULL_HOURS,
        "new_full_hours": 400.0,
    }


@pytest.mark.parametrize("reason", ["", "   "])
def test_a_change_needs_a_reason(db_session: Session, admin: Actor, member: Actor, reason: str) -> None:
    project = _submitted(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason=reason)

    assert set(caught.value.errors) == {"reason"}
    assert project.current_revision.hours_adjusted is None
    assert _events(db_session) == []


@pytest.mark.parametrize("hours", [0.0, -5.0, compute_requests.MAX_HOURS + 1])
def test_hours_out_of_range_are_refused(db_session: Session, admin: Actor, member: Actor, hours: float) -> None:
    project = _submitted(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        compute_requests.adjust_hours(db_session, admin, project, hours=hours, full_hours=None, reason="Partner ask.")

    assert set(caught.value.errors) == {"hours"}


def test_blank_or_the_teams_own_hours_give_back_the_teams_hours(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = _submitted(db_session, member)
    revision = project.current_revision
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=400.0, reason="Partner ask.")

    assert compute_requests.adjust_hours(
        db_session, admin, project, hours=None, full_hours=TEAM_FULL_HOURS, reason="The partner took the original."
    )

    assert (revision.hours_adjusted, revision.full_hours_adjusted) == (None, None)
    assert (revision.poc_hours, revision.full_hours) == (TEAM_HOURS, TEAM_FULL_HOURS)
    assert [event.payload["new_hours"] for event in _events(db_session)] == [40.0, TEAM_HOURS]


def test_saving_the_same_hours_again_changes_and_audits_nothing(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = _submitted(db_session, member)
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Partner ask.")

    assert not compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Again.")
    assert len(_events(db_session)) == 1


def test_an_approved_project_changes_its_approved_revision_not_a_pending_amendment(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, member)
    approved = project.approved_revision
    amendment = projects.start_amendment(db_session, member, project=project)

    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Partner ask.")

    assert approved.hours_adjusted == 40.0
    assert amendment.hours_adjusted is None


def test_a_draft_is_what_the_packet_sends_so_its_hours_can_change(
    db_session: Session, weave, admin: Actor, member: Actor
) -> None:
    project = _draft(db_session, member)

    assert compute_requests.revision_for(project) is project.current_revision
    assert compute_requests.can_adjust(admin, project)
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Partner ask.")

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows
    assert row.gpu.hours == 40.0


def test_an_amendment_keeps_the_finished_products_change_as_what_it_needs_now(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, member)
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=400.0, reason="Partner ask.")

    amendment = projects.start_amendment(db_session, member, project=project)

    # The amendment's "what you need now" starts as the finished product's estimate, so its change comes with it.
    assert (amendment.hours_adjusted, amendment.full_hours_adjusted) == (400.0, 400.0)
    assert amendment.poc_hours == 400.0


def test_a_change_made_after_the_amendment_opened_goes_to_it_too(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, member)
    amendment = projects.start_amendment(db_session, member, project=project)

    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=400.0, reason="Partner ask.")

    assert project.approved_revision.hours_adjusted == 40.0
    assert (amendment.hours_adjusted, amendment.full_hours_adjusted) == (400.0, 400.0)


def test_an_amendment_whose_team_changed_the_hours_keeps_the_teams_new_ask(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, member)
    amendment = projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, budget_estimate=estimate(5_000, hours=250.0))

    compute_requests.adjust_hours(db_session, admin, project, hours=None, full_hours=400.0, reason="Partner ask.")

    assert (amendment.hours_adjusted, amendment.full_hours_adjusted) == (None, 400.0)


def test_a_rejected_revisions_change_carries_to_the_reopened_draft(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = _submitted(db_session, member)
    rejected = project.current_revision
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Partner ask.")

    projects.record_review(
        db_session,
        reviewer,
        revision=rejected,
        decision=ReviewDecision.REJECT,
        source=ReviewSource.WEB,
        weave_client=weave,
        reason="Needs a dataset.",
    )
    db_session.refresh(project)

    draft = project.current_revision
    assert draft is not rejected
    assert draft.hours_adjusted == 40.0
    assert compute_requests.revision_for(project) is draft


def test_pricing_the_same_estimate_again_keeps_the_change_but_new_hours_from_the_team_replace_it(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = _draft(db_session, member)
    draft = project.current_revision
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=400.0, reason="Partner ask.")

    # Saving the form prices the same card and hours again: a new total, the same ask.
    projects.update_draft(db_session, member, project=project, budget_estimate=estimate(2_000, hours=TEAM_HOURS))
    assert draft.hours_adjusted == 40.0

    projects.update_draft(
        db_session, member, project=project, full_budget_estimate=estimate(20_000, hours=TEAM_FULL_HOURS + 50)
    )
    assert (draft.hours_adjusted, draft.full_hours_adjusted) == (40.0, None)
    assert draft.full_hours == TEAM_FULL_HOURS + 50


def test_a_project_with_no_revision_has_no_hours_to_change(db_session: Session, admin: Actor, member: Actor) -> None:
    project = _draft(db_session, member)
    project.current_revision = None
    db_session.flush()

    assert not compute_requests.can_adjust(admin, project)
    with pytest.raises(InvalidState):
        compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Partner ask.")


def test_a_section_without_an_estimate_has_no_hours_to_change(db_session: Session, admin: Actor, member: Actor) -> None:
    project = _submitted(db_session, member)
    project.current_revision.full_budget_estimate = None
    db_session.flush()

    with pytest.raises(ValidationFailed) as caught:
        compute_requests.adjust_hours(db_session, admin, project, hours=None, full_hours=400.0, reason="Partner ask.")

    assert set(caught.value.errors) == {"full_hours"}


def test_only_an_admin_may_change_the_hours(db_session: Session, reviewer: Actor, member: Actor, make_actor) -> None:
    project = _submitted(db_session, member)
    other = make_actor(groups=frozenset({GROUP_MEMBER}))

    for actor in (reviewer, member, other):
        assert not compute_requests.can_adjust(actor, project)
        with pytest.raises(NotAllowed):
            compute_requests.adjust_hours(db_session, actor, project, hours=40.0, full_hours=None, reason="Mine.")


@pytest.mark.parametrize("accepted", [True, False])
def test_an_admin_on_or_invited_to_the_team_may_not_change_its_hours(
    db_session: Session, member: Actor, make_actor, accepted: bool
) -> None:
    project = _submitted(db_session, member)
    teammate = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))
    add_to_team(db_session, project, teammate, accepted=accepted)

    assert not compute_requests.can_adjust(teammate, project)
    with pytest.raises(NotAllowed):
        compute_requests.adjust_hours(db_session, teammate, project, hours=40.0, full_hours=None, reason="Mine.")


def test_the_funder_packet_sends_the_changed_hours(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, member, budget_estimate=estimate(1_000, name="A100", hours=12.0))
    compute_requests.adjust_hours(db_session, admin, project, hours=40.0, full_hours=None, reason="Partner ask.")

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.gpu.text == "1× A100 for 40 hours (40 GPU-hours), interruptible"
    assert row.full_gpu.hours == TEAM_FULL_HOURS
