"""An admin's change to the compute a team asked for (`krater.services.compute_requests`): who may make it, which
revision it changes, how later revisions keep it, the reason it needs, and the audit of each change."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, ReviewDecision, ReviewSource
from krater.services import compute_requests, funder_packet, projects
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, Actor
from krater.services.compute_requests import AskChange
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from tests.factories import approved_project, draft_project, estimate, gpu_price, submitted_project
from tests.services.conftest import add_to_team

# `tests.factories.APPLICATION` asks for 1× RTX4090: 10 hours for the proof of concept, 100 for the finished product.
TEAM_HOURS, TEAM_FULL_HOURS = 10.0, 100.0
NONE = AskChange()


@pytest.fixture(autouse=True)
def _a100_is_priced(db_session: Session) -> None:
    gpu_price(db_session, "A100")


def _events(db_session: Session) -> list[AuditEvent]:
    return list(
        db_session.scalars(
            sa.select(AuditEvent)
            .where(AuditEvent.action == compute_requests.AUDIT_ADJUST)
            .order_by(AuditEvent.created_at)
        )
    )


def _adjust(db_session: Session, actor: Actor, project, *, poc=NONE, full=NONE, reason="Partner ask.") -> bool:
    return compute_requests.adjust_compute(db_session, actor, project, poc=poc, full=full, reason=reason)


def test_an_admin_changes_the_gpu_and_hours_with_a_reason_and_it_is_audited(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = submitted_project(db_session, member)
    revision = project.current_revision

    changed = _adjust(
        db_session,
        admin,
        project,
        poc=AskChange(accelerator_name="A100", accelerator_count=2, hours=40.0),
        full=AskChange(hours=400.0),
        reason="  OSPool asked for A100s.  ",
    )

    assert changed
    assert revision.estimate_adjusted == {"accelerator_name": "A100", "accelerator_count": 2, "hours": 40.0}
    assert revision.full_estimate_adjusted == {"hours": 400.0}
    assert compute_requests.ask_text(revision.poc_ask) == "2× A100 for 40 hours"
    assert compute_requests.ask_text(revision.full_ask) == "1× RTX4090 for 400 hours"
    # The team's estimate stays as they made it.
    assert revision.budget_estimate["hours"] == TEAM_HOURS
    assert revision.budget_estimate["accelerator_name"] == "RTX4090"
    [event] = _events(db_session)
    assert event.actor_id == admin.user.id
    assert event.reason == "OSPool asked for A100s."
    assert event.payload["revision_id"] == str(revision.id)
    assert event.payload["changes"]["poc"]["old"]["hours"] == TEAM_HOURS
    assert event.payload["changes"]["poc"]["new"]["accelerator_name"] == "A100"
    assert event.payload["changes"]["full"]["new"]["hours"] == 400.0


@pytest.mark.parametrize("reason", ["   "])
def test_a_change_needs_a_reason(db_session: Session, admin: Actor, member: Actor, reason: str) -> None:
    project = submitted_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, poc=AskChange(hours=40.0), reason=reason)

    assert set(caught.value.errors) == {"reason"}
    assert project.current_revision.estimate_adjusted is None
    assert _events(db_session) == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (AskChange(hours=0.0), "poc_hours"),
        (AskChange(hours=compute_requests.MAX_HOURS + 1), "poc_hours"),
        (AskChange(accelerator_count=0), "poc_gpu_count"),
        (AskChange(accelerator_count=compute_requests.MAX_GPUS + 1), "poc_gpu_count"),
        (AskChange(accelerator_name="  "), "poc_gpu"),
        (AskChange(cpu_cores=8), "poc_cpu_cores"),
    ],
)
def test_a_bad_ask_is_refused_by_the_field(
    db_session: Session, admin: Actor, member: Actor, change: AskChange, field: str
) -> None:
    project = submitted_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, poc=change)

    assert set(caught.value.errors) == {field}


def test_a_cpu_only_estimate_changes_its_cores_ram_and_instances(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    cpu = {**estimate(), "accelerator_name": "CPU only", "cpu_cores": 16}
    project = submitted_project(db_session, member, budget_estimate=cpu)

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, poc=AskChange(accelerator_count=2))
    assert set(caught.value.errors) == {"poc_gpu_count"}

    _adjust(db_session, admin, project, poc=AskChange(cpu_cores=4, memory_gb=8.0, instances=100))
    revision = project.current_revision
    assert revision.estimate_adjusted == {"cpu_cores": 4, "memory_gb": 8.0, "instances": 100}
    assert (
        compute_requests.ask_text(revision.poc_ask) == "CPU only, 100 instances of 4 cores, 8 GB RAM each for 10 hours"
    )


def test_a_gpu_estimate_can_be_made_cpu_only_and_back(db_session: Session, admin: Actor, member: Actor) -> None:
    # A team that picked "another card" for CPU work, as some did before Krater had CPU only.
    project = submitted_project(db_session, member, budget_estimate=estimate(name="OSPool CPU (placeholder)"))
    revision = project.current_revision

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, poc=AskChange(accelerator_name="CPU only"))
    assert set(caught.value.errors) == {"poc_cpu_cores"}

    _adjust(db_session, admin, project, poc=AskChange(accelerator_name="CPU only", cpu_cores=1, memory_gb=2.0))
    assert compute_requests.ask_text(revision.poc_ask) == "CPU only, 1 core, 2 GB RAM for 10 hours"

    _adjust(db_session, admin, project, poc=AskChange(accelerator_name="A100", accelerator_count=2))
    assert compute_requests.ask_text(revision.poc_ask) == "2× A100 for 10 hours"


def test_a_cpu_only_estimate_can_be_made_a_gpu(db_session: Session, admin: Actor, member: Actor) -> None:
    cpu = {**estimate(), "accelerator_name": "CPU only", "cpu_cores": 16, "memory_gb": 32.0, "instances": 4}
    project = submitted_project(db_session, member, budget_estimate=cpu)

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, poc=AskChange(accelerator_name="A100", instances=2))
    assert set(caught.value.errors) == {"poc_instances"}

    _adjust(db_session, admin, project, poc=AskChange(accelerator_name="A100"))
    revision = project.current_revision
    assert revision.estimate_adjusted == {"accelerator_name": "A100", "cpu_cores": 0}
    assert compute_requests.ask_text(revision.poc_ask) == "1× A100 for 10 hours"
    # Blank keeps the team's own: CPU only again.
    _adjust(db_session, admin, project, poc=AskChange())
    assert revision.estimate_adjusted is None


def test_saving_an_old_cpu_estimate_again_isnt_a_change_to_its_ask() -> None:
    old = {**estimate(), "accelerator_name": "CPU only", "cpu_cores": 16}
    assert compute_requests.estimate_ask(old) == compute_requests.estimate_ask({**old, "instances": 1})


def test_blank_or_the_teams_own_values_give_back_the_teams_ask(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = submitted_project(db_session, member)
    revision = project.current_revision
    _adjust(db_session, admin, project, poc=AskChange(accelerator_name="A100", hours=40.0), full=AskChange(hours=400.0))

    assert _adjust(
        db_session, admin, project, poc=AskChange(accelerator_name="RTX4090"), full=AskChange(hours=TEAM_FULL_HOURS)
    )

    assert (revision.estimate_adjusted, revision.full_estimate_adjusted) == (None, None)
    assert revision.poc_ask["hours"] == TEAM_HOURS


def test_saving_the_same_ask_again_changes_and_audits_nothing(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0))

    assert not _adjust(db_session, admin, project, poc=AskChange(hours=40.0), reason="Again.")
    assert len(_events(db_session)) == 1


def test_an_approved_project_changes_its_approved_revision_and_an_open_amendment_follows(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    approved = project.approved_revision
    amendment = projects.start_amendment(db_session, member, project=project)

    _adjust(db_session, admin, project, poc=AskChange(hours=40.0), full=AskChange(hours=400.0))

    assert approved.estimate_adjusted == {"hours": 40.0}
    # Each estimate follows the change to the same estimate: the amendment's "what you need now" started as a copy of
    # the finished product's, but a change to the finished product isn't a change to what the team needs now.
    assert (amendment.estimate_adjusted, amendment.full_estimate_adjusted) == (None, {"hours": 400.0})


def test_an_amendment_keeps_the_finished_products_change_on_the_finished_product_only(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0), full=AskChange(hours=400.0))

    amendment = projects.start_amendment(db_session, member, project=project)

    assert amendment.poc_ask["hours"] == TEAM_FULL_HOURS
    assert amendment.full_ask["hours"] == 400.0


def test_an_amendment_whose_team_changed_its_ask_keeps_the_teams_new_ask(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    amendment = projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, full_budget_estimate=estimate(5_000, hours=250.0))

    _adjust(db_session, admin, project, full=AskChange(hours=400.0))

    assert (amendment.estimate_adjusted, amendment.full_estimate_adjusted) == (None, None)


def test_a_rejected_revisions_change_carries_to_the_reopened_draft(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = submitted_project(db_session, member)
    rejected = project.current_revision
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0))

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
    assert draft.estimate_adjusted == {"hours": 40.0}
    assert compute_requests.revision_for(project) is draft


def test_pricing_the_same_estimate_again_keeps_the_change_but_a_new_ask_from_the_team_replaces_it(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = draft_project(db_session, member)
    draft = project.current_revision
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0), full=AskChange(hours=400.0))

    # Saving the form prices the same GPU and hours again: a new total, the same ask.
    projects.update_draft(db_session, member, project=project, budget_estimate=estimate(2_000, hours=TEAM_HOURS))
    assert draft.estimate_adjusted == {"hours": 40.0}

    projects.update_draft(
        db_session, member, project=project, full_budget_estimate=estimate(20_000, hours=TEAM_FULL_HOURS + 50)
    )
    assert (draft.estimate_adjusted, draft.full_estimate_adjusted) == ({"hours": 40.0}, None)


def test_a_draft_is_what_the_packet_sends_so_it_can_change(
    db_session: Session, weave, admin: Actor, member: Actor
) -> None:
    project = draft_project(db_session, member)

    assert compute_requests.can_adjust(admin, project)
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0))

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows
    assert row.gpu.hours == 40.0


def test_a_project_with_no_revision_has_nothing_to_change(db_session: Session, admin: Actor, member: Actor) -> None:
    project = draft_project(db_session, member)
    project.current_revision = None
    db_session.flush()

    assert not compute_requests.can_adjust(admin, project)
    with pytest.raises(InvalidState):
        _adjust(db_session, admin, project, poc=AskChange(hours=40.0))


def test_a_section_without_an_estimate_has_nothing_to_change(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)
    project.current_revision.full_budget_estimate = None
    db_session.flush()

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, full=AskChange(hours=400.0))

    assert set(caught.value.errors) == {"full_hours"}


def test_only_an_admin_may_change_the_compute(db_session: Session, reviewer: Actor, member: Actor, make_actor) -> None:
    project = submitted_project(db_session, member)
    other = make_actor(groups=frozenset({GROUP_MEMBER}))

    for actor in (reviewer, member, other):
        assert not compute_requests.can_adjust(actor, project)
        with pytest.raises(NotAllowed):
            _adjust(db_session, actor, project, poc=AskChange(hours=40.0))


@pytest.mark.parametrize("accepted", [True, False])
def test_an_admin_on_or_invited_to_the_team_may_not_change_its_compute(
    db_session: Session, member: Actor, make_actor, accepted: bool
) -> None:
    project = submitted_project(db_session, member)
    teammate = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))
    add_to_team(db_session, project, teammate, accepted=accepted)

    assert not compute_requests.can_adjust(teammate, project)
    with pytest.raises(NotAllowed):
        _adjust(db_session, teammate, project, poc=AskChange(hours=40.0))


def test_the_funder_packet_sends_the_changed_compute(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member)
    _adjust(db_session, admin, project, poc=AskChange(accelerator_name="A100", accelerator_count=2, hours=40.0))

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.gpu.text == "2× A100 for 40 hours (80 GPU-hours), interruptible"
    assert row.full_gpu.hours == TEAM_FULL_HOURS


def test_a_cpu_only_projects_new_hours_reach_the_funder_packet(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    cpu = {**estimate(), "accelerator_name": "CPU only", "cpu_cores": 16}
    project = approved_project(db_session, weave, reviewer, member, budget_estimate=cpu)

    _adjust(db_session, admin, project, poc=AskChange(hours=200.0))

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows
    assert (row.gpu.cpu_cores, row.gpu.hours) == (16, 200.0)


def test_the_packet_counts_every_cpu_instances_core_hours(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    cpu = {**estimate(), "accelerator_name": "CPU only", "cpu_cores": 4, "memory_gb": 8.0, "instances": 100}
    project = approved_project(db_session, weave, reviewer, member, budget_estimate=cpu)

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.gpu.text == (
        "CPU only, 100 instances of 4 cores, 8 GB RAM each for 10 hours (4,000 core-hours), interruptible"
    )


def test_the_change_log_lists_compute_changes_newest_first(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0), reason="First.")
    [first] = _events(db_session)
    first.created_at -= timedelta(minutes=5)  # one transaction gives both the same time
    _adjust(db_session, admin, project, poc=AskChange(hours=50.0), reason="Second.")

    log = compute_requests.change_log(db_session, project)

    assert [entry.reason for entry in log] == ["Second.", "First."]
    [change] = log[0].changes
    assert change.label == "Proof-of-concept compute"
    assert "40 hours" in change.old and "50 hours" in change.new
    assert compute_requests.actor_subs(log) == {admin.user.weave_sub}


def test_a_gpu_krater_does_not_price_is_refused(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        _adjust(db_session, admin, project, poc=AskChange(accelerator_name="Imaginary GPU 9000"))

    assert set(caught.value.errors) == {"poc_gpu"}


def test_a_count_the_estimate_left_out_is_one_gpu(db_session: Session, admin: Actor, member: Actor) -> None:
    no_count = {**estimate(), "accelerator_count": None}
    project = submitted_project(db_session, member, budget_estimate=no_count)

    assert not _adjust(db_session, admin, project, poc=AskChange(accelerator_count=1))
    assert project.current_revision.estimate_adjusted is None


def test_a_finished_product_change_isnt_copied_to_what_an_amendment_needs_now_when_both_ask_the_same(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    same = estimate(1_000, hours=TEAM_HOURS)
    project = approved_project(db_session, weave, reviewer, member, budget_estimate=same, full_budget_estimate=same)
    amendment = projects.start_amendment(db_session, member, project=project)

    _adjust(db_session, admin, project, full=AskChange(hours=400.0))

    # Seen on production (Dec 17, 2026): one change showed on both of the amendment's estimates.
    assert (amendment.estimate_adjusted, amendment.full_estimate_adjusted) == (None, {"hours": 400.0})


def test_a_reason_too_long_to_post_is_refused(db_session: Session, admin: Actor, member: Actor) -> None:
    project = submitted_project(db_session, member)

    with pytest.raises(ValidationFailed) as caught:
        _adjust(
            db_session, admin, project, poc=AskChange(hours=40.0), reason="x" * (compute_requests.MAX_REASON_CHARS + 1)
        )

    assert set(caught.value.errors) == {"reason"}


def _partner_estimate(machines: int = 8) -> dict:
    return {**estimate(), "provider": "partner", "machines": machines, "accelerator_count": 2, "other_gpu": False}


def test_an_admin_changes_how_many_partner_machines_and_the_packet_counts_them_all(
    db_session: Session, weave, admin: Actor, reviewer: Actor, member: Actor
) -> None:
    project = approved_project(db_session, weave, reviewer, member, budget_estimate=_partner_estimate())
    revision = project.approved_revision
    assert compute_requests.ask_text(revision.poc_ask) == (
        "8 machines with 2× RTX4090 each on partner compute for 10 hours"
    )

    _adjust(db_session, admin, project, poc=AskChange(machines=4))

    assert revision.estimate_adjusted == {"machines": 4}
    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows
    assert row.gpu.text == "4 machines with 2× RTX4090 each for 10 hours (80 GPU-hours), interruptible"


def test_partner_machines_made_cpu_only_are_no_longer_partner_compute(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = draft_project(db_session, member, budget_estimate=_partner_estimate())

    _adjust(db_session, admin, project, poc=AskChange(accelerator_name="CPU only", cpu_cores=4))

    assert compute_requests.ask_text(project.current_revision.poc_ask) == "CPU only, 4 cores for 10 hours"
    assert not compute_requests.is_partner(project.current_revision.poc_ask)


@pytest.mark.parametrize("machines", [0, 65])
def test_a_bad_number_of_machines_is_refused(db_session: Session, admin: Actor, member: Actor, machines: int) -> None:
    partner = draft_project(db_session, member, budget_estimate=_partner_estimate())
    with pytest.raises(ValidationFailed) as refused:
        _adjust(db_session, admin, partner, poc=AskChange(machines=machines))
    assert set(refused.value.errors) == {"poc_machines"}


def test_only_partner_compute_has_a_number_of_machines(db_session: Session, admin: Actor, member: Actor) -> None:
    with pytest.raises(ValidationFailed) as refused:
        _adjust(db_session, admin, draft_project(db_session, member), poc=AskChange(machines=2))
    assert set(refused.value.errors) == {"poc_machines"}


def test_a_team_that_changes_its_machines_replaces_the_admins_change(
    db_session: Session, admin: Actor, member: Actor
) -> None:
    project = draft_project(db_session, member, budget_estimate=_partner_estimate())
    _adjust(db_session, admin, project, poc=AskChange(hours=40.0))

    projects.update_draft(db_session, member, project=project, budget_estimate=_partner_estimate(machines=2))

    assert project.current_revision.estimate_adjusted is None
