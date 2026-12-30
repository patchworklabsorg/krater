"""`krater.services.quilt_events`: what Krater tells Quilt, and when.

Every mapping from `docs/quilt-integration.md`, the same-transaction guarantee, the release cap, the
backfill, and the admin Retry/Dismiss actions.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import (
    ApprovalPolicy,
    ApprovalStage,
    AuditEvent,
    BudgetEntry,
    BudgetEntryKind,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
    Project,
    ProjectComputeSettings,
    ProjectStatus,
    QuiltOutbox,
    QuiltOutboxState,
    ReviewDecision,
    ReviewSource,
    SpendSnapshot,
    SpendSource,
)
from krater.services import budget, projects, provider_settings, quilt_events
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.services.quilt_events import (
    BUDGET_COMMITTED,
    BUDGET_RELEASED,
    SPEND_CORRECTED,
    SPEND_RECORDED,
    SUBMISSION_CREATED,
    SUBMISSION_UPDATED,
    event_id,
)
from tests.factories import approve, compute_job, new_project


def _rows(session: Session, project: Project) -> list[QuiltOutbox]:
    session.flush()
    return list(
        session.scalars(
            sa.select(QuiltOutbox).where(QuiltOutbox.external_id == str(project.id)).order_by(QuiltOutbox.seq)
        )
    )


def _types(session: Session, project: Project) -> list[str]:
    return [row.type for row in _rows(session, project)]


def _submit(session: Session, member: Actor, *, budget_cents: int = 100_000, title: str = "Rover") -> Project:
    project = new_project(session, member, title=title, write_up="A rover.", budget_requested_cents=budget_cents)
    return projects.submit(session, member, project=project, criteria_read=True)


def _approved(session: Session, member: Actor, reviewer: Actor, weave, *, budget_cents: int = 100_000) -> Project:
    return approve(session, reviewer, _submit(session, member, budget_cents=budget_cents), weave=weave)


def _spend(session: Session, project: Project, cents: int) -> None:
    session.add(
        SpendSnapshot(project_id=project.id, estimated_spend_cents=cents, source=SpendSource.SKYPILOT_COST_REPORT)
    )
    session.flush()
    quilt_events.sync_project(session, project)


def _cut(session: Session, project: Project, admin: Actor, cents: int) -> None:
    """A cut written straight to the ledger. Admin cuts and reclaims stop at the spend
    (`projects._require_spend_floor`), which is what Quilt still has committed, so they never reach the outbox's
    release cap; these tests check the cap still holds for a cut that does."""
    budget.add_entry(
        session, project=project, kind=BudgetEntryKind.RECLAIM, amount_cents=-cents, actor=admin, reason="Cut."
    )
    quilt_events.sync_project(session, project)


def _entry(session: Session, project: Project) -> BudgetEntry:
    return session.scalars(
        sa.select(BudgetEntry).where(BudgetEntry.project_id == project.id).order_by(BudgetEntry.created_at.desc())
    ).first()


# --------------------------------------------------------------------------------------------------
# submission.created / submission.updated
# --------------------------------------------------------------------------------------------------


def test_a_draft_sends_nothing(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="x", budget_requested_cents=5)
    quilt_events.sync_project(db_session, project)

    assert _rows(db_session, project) == []


def test_withdrawing_a_draft_sends_nothing(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="x", budget_requested_cents=5)
    projects.withdraw(db_session, member, project=project)

    assert _rows(db_session, project) == []


def test_the_first_submission_sends_submission_created(db_session: Session, member: Actor) -> None:
    project = _submit(db_session, member, budget_cents=123_45)

    [row] = _rows(db_session, project)
    revision = project.current_revision
    assert row.type == SUBMISSION_CREATED
    assert row.id == event_id(SUBMISSION_CREATED, project.id)
    assert row.state is QuiltOutboxState.PENDING
    assert row.payload == {
        "external_id": str(project.id),
        "applicant_sub": member.user.weave_sub,
        "title": "Rover",
        "status": "pending_review",
        "requested_cents": 123_45,
        "url": f"{get_settings().base_url.rstrip('/')}/projects/{project.id}",
        "submitted_at": revision.submitted_at.astimezone(UTC).isoformat(),
    }
    assert row.occurred_at == revision.submitted_at
    body = row.event_body()
    assert body["id"] == str(row.id)
    assert body["type"] == SUBMISSION_CREATED
    assert datetime.fromisoformat(body["occurred_at"]) == revision.submitted_at


def test_a_rejection_and_resubmission_send_updates_not_a_second_created(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _submit(db_session, member, budget_cents=10_000)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        reason="Too vague.",
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    projects.update_draft(db_session, member, project=project, title="Rover 2", budget_requested_cents=20_000)
    projects.submit(db_session, member, project=project, criteria_read=True)

    rows = _rows(db_session, project)
    assert [row.type for row in rows] == [SUBMISSION_CREATED, SUBMISSION_UPDATED, SUBMISSION_UPDATED]
    assert rows[1].payload == {"external_id": str(project.id), "status": "changes_requested"}
    assert rows[2].payload == {
        "external_id": str(project.id),
        "title": "Rover 2",
        "status": "pending_review",
        "requested_cents": 20_000,
    }
    assert rows[1].id == event_id(SUBMISSION_UPDATED, project.id, 0)
    assert rows[2].id == event_id(SUBMISSION_UPDATED, project.id, 1)


def test_approval_sends_the_status_and_budget_committed(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=50_000, weave=weave)

    rows = _rows(db_session, project)
    assert [row.type for row in rows] == [SUBMISSION_CREATED, SUBMISSION_UPDATED, BUDGET_COMMITTED]
    assert rows[1].payload == {"external_id": str(project.id), "status": "approved"}
    entry = _entry(db_session, project)
    assert rows[2].id == event_id("budget", entry.id)
    assert rows[2].payload == {
        "external_id": str(project.id),
        "amount_cents": 50_000,
        "actor_sub": reviewer.user.weave_sub,
    }
    assert rows[2].occurred_at == entry.created_at


def test_an_approval_that_does_not_meet_the_policy_yet_sends_nothing(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    db_session.add(ApprovalPolicy(stage=ApprovalStage.PROPOSAL, min_approvals=2))
    project = _submit(db_session, member)
    before = _types(db_session, project)
    approve(db_session, reviewer, project, weave=weave)

    assert _types(db_session, project) == before


def test_an_amendment_increase_sends_the_new_request_then_the_added_budget(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, budget_requested_cents=150_000)
    projects.submit(db_session, member, project=project, criteria_read=True)
    approve(db_session, reviewer, project, weave=weave)

    rows = _rows(db_session, project)[3:]
    assert [row.type for row in rows] == [SUBMISSION_UPDATED, BUDGET_COMMITTED]
    assert rows[0].payload == {"external_id": str(project.id), "requested_cents": 150_000}
    assert rows[1].payload["amount_cents"] == 50_000


def test_an_amendment_decrease_sends_budget_released(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, budget_requested_cents=60_000)
    projects.submit(db_session, member, project=project, criteria_read=True)
    approve(db_session, reviewer, project, weave=weave)

    last = _rows(db_session, project)[-1]
    assert last.type == BUDGET_RELEASED
    assert last.payload == {
        "external_id": str(project.id),
        "amount_cents": 40_000,
        "actor_sub": reviewer.user.weave_sub,
    }


def test_an_unchanged_amendment_budget_is_skipped(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(
        db_session, member, project=project, write_up="A bigger rover.", budget_requested_cents=100_000
    )
    projects.submit(db_session, member, project=project, criteria_read=True)
    approve(db_session, reviewer, project, weave=weave)

    zero = db_session.scalars(
        sa.select(BudgetEntry).where(BudgetEntry.project_id == project.id, BudgetEntry.amount_cents == 0)
    ).one()
    last = _rows(db_session, project)[-1]
    assert last.id == event_id("budget", zero.id)
    assert last.state is QuiltOutboxState.SKIPPED


def test_a_rejected_amendment_puts_the_approved_request_back(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, budget_requested_cents=150_000)
    projects.submit(db_session, member, project=project, criteria_read=True)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        reason="No.",
        source=ReviewSource.WEB,
        weave_client=weave,
    )

    rows = _rows(db_session, project)[3:]
    assert [row.payload for row in rows] == [
        {"external_id": str(project.id), "requested_cents": 150_000},
        {"external_id": str(project.id), "requested_cents": 100_000},
    ]


def test_admin_adjustments_and_reclaims_follow_the_ledger(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    projects.admin_adjust_budget(
        db_session, admin, project=project, amount_cents=25_000, reason="More GPUs.", weave_client=weave
    )
    projects.admin_adjust_budget(
        db_session, admin, project=project, amount_cents=-5_000, reason="Less.", weave_client=weave
    )
    projects.reclaim_budget(db_session, admin, project=project, amount_cents=20_000, reason="Stalled.")

    rows = _rows(db_session, project)[3:]
    assert [(row.type, row.payload["amount_cents"]) for row in rows] == [
        (BUDGET_COMMITTED, 25_000),
        (BUDGET_RELEASED, 5_000),
        (BUDGET_RELEASED, 20_000),
    ]
    assert {row.payload["actor_sub"] for row in rows} == {admin.user.weave_sub}


def test_completion_sends_the_statuses_and_releases_the_unspent_budget(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    _spend(db_session, project, 30_000)
    projects.start_completion(db_session, member, project=project)
    projects.submit_completion(db_session, member, project=project)
    approve(db_session, reviewer, project, weave=weave)

    rows = _rows(db_session, project)[3:]
    assert [(row.type, row.payload) for row in rows] == [
        (SPEND_RECORDED, {"external_id": str(project.id), "spent_cents_total": 30_000}),
        (SUBMISSION_UPDATED, {"external_id": str(project.id), "status": "pending_completion_review"}),
        (SUBMISSION_UPDATED, {"external_id": str(project.id), "status": "completed"}),
        (
            BUDGET_RELEASED,
            {"external_id": str(project.id), "amount_cents": 70_000, "actor_sub": reviewer.user.weave_sub},
        ),
    ]


def test_withdrawal_sends_the_status_and_releases_the_rest(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    _spend(db_session, project, 10_000)
    projects.withdraw(db_session, member, project=project)

    rows = _rows(db_session, project)[-2:]
    assert [(row.type, row.payload.get("status"), row.payload.get("amount_cents")) for row in rows] == [
        (SUBMISSION_UPDATED, "withdrawn", None),
        (BUDGET_RELEASED, None, 90_000),
    ]


def test_withdrawing_a_pending_submission_sends_only_the_status(db_session: Session, member: Actor) -> None:
    project = _submit(db_session, member)
    projects.withdraw(db_session, member, project=project)

    assert _types(db_session, project) == [SUBMISSION_CREATED, SUBMISSION_UPDATED]


# --------------------------------------------------------------------------------------------------
# spend.recorded
# --------------------------------------------------------------------------------------------------


def test_spend_is_sent_as_the_cumulative_total_only_when_it_changes(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave)
    _spend(db_session, project, 1_000)
    _spend(db_session, project, 1_000)
    _spend(db_session, project, 2_500)

    spend_rows = [row for row in _rows(db_session, project) if row.type == SPEND_RECORDED]
    assert [row.payload["spent_cents_total"] for row in spend_rows] == [1_000, 2_500]
    latest = db_session.scalars(
        sa.select(SpendSnapshot).where(SpendSnapshot.project_id == project.id).order_by(SpendSnapshot.taken_at.desc())
    ).first()
    assert spend_rows[-1].id == event_id("spend", latest.id)
    assert spend_rows[-1].occurred_at == latest.taken_at


def test_a_lower_total_is_sent_as_a_correction_with_a_reason(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _spend(db_session, project, 2_500)
    _spend(db_session, project, 1_800)
    _spend(db_session, project, 1_800)
    _spend(db_session, project, 2_000)

    spend_rows = [row for row in _rows(db_session, project) if row.type in (SPEND_RECORDED, SPEND_CORRECTED)]
    assert [(row.type, row.payload["spent_cents_total"]) for row in spend_rows] == [
        (SPEND_RECORDED, 2_500),
        (SPEND_CORRECTED, 1_800),
        (SPEND_RECORDED, 2_000),
    ]
    assert spend_rows[1].payload["reason"]


def test_a_correction_takes_off_the_overspend_first_as_quilt_does(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    """Quilt's own example (docs/patch-api.md, `spend.corrected`): commitment 10000, spend 12000, corrected to 9000:
    the overspend goes to 0 and 1000 of drawdown comes back, so 1000 stays committed."""
    project = _approved(db_session, member, reviewer, weave, budget_cents=10_000)
    _spend(db_session, project, 12_000)
    _spend(db_session, project, 9_000)
    # Releasing more than Quilt's remaining 1000 is capped at 1000.
    _cut(db_session, project, admin, 5_000)

    last = _rows(db_session, project)[-1]
    assert (last.type, last.payload["amount_cents"]) == (BUDGET_RELEASED, 1_000)


# --------------------------------------------------------------------------------------------------
# The release cap
# --------------------------------------------------------------------------------------------------


def test_a_release_is_capped_at_what_quilt_still_has_committed(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    _spend(db_session, project, 80_000)  # Quilt draws down 80_000; 20_000 stays committed
    _cut(db_session, project, admin, 50_000)

    last = _rows(db_session, project)[-1]
    assert (last.type, last.payload["amount_cents"], last.state) == (BUDGET_RELEASED, 20_000, QuiltOutboxState.PENDING)

    # Nothing is left in Quilt, so a further release is stored as skipped and never sent.
    _cut(db_session, project, admin, 10_000)
    last = _rows(db_session, project)[-1]
    assert last.state is QuiltOutboxState.SKIPPED
    assert last.last_error == "Nothing left to release in Quilt."


def test_a_skipped_release_is_never_sent_later(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=10_000, weave=weave)
    _spend(db_session, project, 10_000)
    _cut(db_session, project, admin, 5_000)
    projects.admin_adjust_budget(
        db_session, admin, project=project, amount_cents=50_000, reason="More.", weave_client=weave
    )

    rows = _rows(db_session, project)
    assert [(row.type, row.state) for row in rows[-2:]] == [
        (BUDGET_RELEASED, QuiltOutboxState.SKIPPED),
        (BUDGET_COMMITTED, QuiltOutboxState.PENDING),
    ]
    count = len(rows)
    quilt_events.sync_project(db_session, project)
    assert len(_rows(db_session, project)) == count


def test_a_new_commitment_covers_earlier_overspend_before_the_release_cap(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, budget_cents=10_000, weave=weave)
    _spend(db_session, project, 12_000)  # 2_000 over the commitment
    projects.admin_adjust_budget(
        db_session, admin, project=project, amount_cents=5_000, reason="More.", weave_client=weave
    )
    # Quilt uses 2_000 of the new 5_000 to cover the overspend, so 3_000 stays committed.
    _cut(db_session, project, admin, 4_000)

    last = _rows(db_session, project)[-1]
    assert (last.type, last.payload["amount_cents"], last.state) == (BUDGET_RELEASED, 3_000, QuiltOutboxState.PENDING)


# --------------------------------------------------------------------------------------------------
# Transactions, idempotence and the backfill
# --------------------------------------------------------------------------------------------------


# --------------------------------------------------------------------------------------------------
# Projects that can't spend cash
# --------------------------------------------------------------------------------------------------


def _allow(session: Session, admin: Actor, project: Project, names: list[str] | None) -> None:
    provider_settings.set_allowed(session, admin, project, names, reason="Partner pilot.")


def _budget_events(session: Session, project: Project) -> list[tuple[str, int]]:
    return [
        (row.type, row.payload["amount_cents"])
        for row in _rows(session, project)
        if row.type in (BUDGET_COMMITTED, BUDGET_RELEASED)
    ]


def _partner_spend(session: Session, project: Project, total: int, *, cash: int = 0) -> None:
    session.add(
        SpendSnapshot(
            project_id=project.id,
            estimated_spend_cents=total,
            cash_spend_cents=cash,
            source=SpendSource.VAST_ESTIMATE,
        )
    )
    session.flush()
    quilt_events.sync_project(session, project)


def test_limiting_a_project_to_partner_compute_releases_its_commitment(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])

    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 70_000), (BUDGET_RELEASED, 70_000)]
    row = _rows(db_session, project)[-1]
    assert row.id == event_id("cash_commitment", project.id, 0)
    assert row.payload["actor_sub"] == admin.user.weave_sub
    assert budget.ceiling_cents(db_session, project) == 70_000

    _partner_spend(db_session, project, 5_000)
    quilt_events.sync_project(db_session, project)
    assert len(_budget_events(db_session, project)) == 2


def test_a_project_limited_before_this_rule_is_released_on_its_next_sync(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])
    db_session.delete(_rows(db_session, project)[-1])
    db_session.flush()

    _partner_spend(db_session, project, 5_000)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 70_000), (BUDGET_RELEASED, 70_000)]


def test_only_what_cash_spend_left_is_released_and_a_later_correction_too(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    _spend(db_session, project, 4_000)
    _allow(db_session, admin, project, ["lambda", "partner"])
    assert _budget_events(db_session, project)[-1] == (BUDGET_RELEASED, 6_000)

    _partner_spend(db_session, project, 3_500, cash=3_500)
    assert _budget_events(db_session, project)[-1] == (BUDGET_RELEASED, 500)


def test_a_cash_provider_commits_what_is_left_of_the_budget_again(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])
    _partner_spend(db_session, project, 5_000)
    _allow(db_session, admin, project, ["partner", "vast"])
    assert _budget_events(db_session, project)[-1] == (BUDGET_COMMITTED, 65_000)

    quilt_events.sync_project(db_session, project)
    assert len(_budget_events(db_session, project)) == 3

    _allow(db_session, admin, project, ["partner"])
    assert _budget_events(db_session, project)[-1] == (BUDGET_RELEASED, 65_000)


def test_a_grant_to_a_partner_only_project_nets_to_nothing(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _submit(db_session, member, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])
    approve(db_session, reviewer, project, weave=weave)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 70_000), (BUDGET_RELEASED, 70_000)]


@pytest.mark.parametrize("names", [["vast"], ["partner", "vast"], ["partner", "a-provider-since-removed"]])
def test_a_project_that_may_spend_cash_keeps_its_commitment(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave, names: list[str]
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave)
    _allow(db_session, admin, project, ["vast"])
    db_session.get(ProjectComputeSettings, project.id).allowed_providers = names
    quilt_events.sync_project(db_session, project)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 100_000)]


def test_a_cash_job_left_from_before_keeps_the_commitment_until_it_ends(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    now = datetime.now(UTC)
    job = compute_job(db_session, project, member, provider="vast", state=ComputeJobState.QUEUED, queued_at=now)
    machine = ComputeInstance(
        job_id=job.id,
        attempt=1,
        provider="vast",
        label="krater-test",
        interruptible=True,
        state=ComputeInstanceState.RUNNING,
        provider_offer_id="1",
        gpu_name="RTX 3060",
        gpu_microusd=50_000,
        disk_microusd=0,
    )
    db_session.add(machine)
    _allow(db_session, admin, project, ["partner"])
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 70_000)]

    job.state = ComputeJobState.CANCELLED
    db_session.flush()
    quilt_events.sync_limited_projects(db_session)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 70_000)]

    machine.state = ComputeInstanceState.DESTROYED
    db_session.flush()
    quilt_events.sync_limited_projects(db_session)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 70_000), (BUDGET_RELEASED, 70_000)]


def test_a_refused_release_or_commitment_is_not_sent_twice(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    for names, sent in ((["partner"], (BUDGET_RELEASED, 70_000)), (["vast"], (BUDGET_COMMITTED, 70_000))):
        _allow(db_session, admin, project, names)
        row = _rows(db_session, project)[-1]
        row.state = QuiltOutboxState.FAILED
        before = _budget_events(db_session, project)
        assert before[-1] == sent
        quilt_events.sync_project(db_session, project)
        assert _budget_events(db_session, project) == before

        quilt_events.admin_retry(db_session, admin, row_id=row.id, reason="Quilt is fixed.")
        quilt_events.sync_project(db_session, project)
        assert _budget_events(db_session, project) == before


def test_a_dismissed_release_is_replaced_with_the_amount_right_by_then(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])
    row = _rows(db_session, project)[-1]
    row.state = QuiltOutboxState.FAILED
    db_session.flush()
    _partner_spend(db_session, project, 1_000, cash=1_000)
    quilt_events.admin_dismiss(db_session, admin, row_id=row.id, reason="Wrong.")
    assert _budget_events(db_session, project)[-1] == (BUDGET_RELEASED, 69_000)


def test_a_commitment_after_a_dismissed_release_is_released_again(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])
    release = _rows(db_session, project)[-1]
    _partner_spend(db_session, project, 5_000)
    _allow(db_session, admin, project, ["partner", "vast"])
    assert _budget_events(db_session, project)[-1] == (BUDGET_COMMITTED, 65_000)

    release.state = QuiltOutboxState.FAILED
    db_session.flush()
    quilt_events.admin_dismiss(db_session, admin, row_id=release.id, reason="Wrong.")
    quilt_events.sync_project(db_session, project)
    assert _budget_events(db_session, project)[-1] == (BUDGET_RELEASED, 70_000)
    count = len(_budget_events(db_session, project))
    quilt_events.sync_project(db_session, project)
    assert len(_budget_events(db_session, project)) == count


@pytest.mark.parametrize("dismiss", [False, True])
def test_budget_spent_without_cash_is_not_committed_when_a_later_grant_is_refused(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave, dismiss: bool
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=70_000)
    _allow(db_session, admin, project, ["partner"])
    _partner_spend(db_session, project, 5_000)
    _allow(db_session, admin, project, ["partner", "vast"])
    budget.add_entry(
        db_session,
        project=project,
        kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
        amount_cents=30_000,
        actor=admin,
        reason="More.",
    )
    quilt_events.sync_project(db_session, project)
    grant = _rows(db_session, project)[-1]
    grant.state = QuiltOutboxState.FAILED
    db_session.flush()
    before = _budget_events(db_session, project)
    if dismiss:
        quilt_events.admin_dismiss(db_session, admin, row_id=grant.id, reason="No.")
    quilt_events.sync_limited_projects(db_session)
    assert _budget_events(db_session, project) == before


@pytest.mark.parametrize("names", [None, ["partner", "vast"]])
def test_a_mixed_project_keeps_only_what_is_left_of_its_budget_committed(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave, names: list[str] | None
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    if names is not None:
        _allow(db_session, admin, project, names)
    _partner_spend(db_session, project, 99)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 10_000)]

    _partner_spend(db_session, project, 5_000, cash=1_000)
    assert _budget_events(db_session, project)[1:] == [(BUDGET_RELEASED, 4_000)]
    row = _rows(db_session, project)[-1]
    assert row.payload["actor_sub"] == (reviewer if names is None else admin).user.weave_sub
    assert quilt_events._replay(db_session, str(project.id)).remaining_cents == 5_000

    # A corrected estimate gives some of it back; cash spend alone changes nothing here.
    _partner_spend(db_session, project, 4_500, cash=1_000)
    assert _budget_events(db_session, project)[2:] == [(BUDGET_COMMITTED, 500)]
    _partner_spend(db_session, project, 5_500, cash=2_000)
    assert len(_budget_events(db_session, project)) == 3


def test_a_mixed_project_over_its_budget_releases_only_what_quilt_has(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    _partner_spend(db_session, project, 11_000, cash=5_000)
    assert _budget_events(db_session, project)[1:] == [(BUDGET_RELEASED, 5_000)]


def test_a_completed_mixed_project_leaves_nothing_committed(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    _partner_spend(db_session, project, 3_050, cash=3_000)
    projects.withdraw(db_session, admin, project=project, reason="Done.")
    assert _budget_events(db_session, project)[1:] == [(BUDGET_RELEASED, 6_950), (BUDGET_RELEASED, 50)]
    assert quilt_events._replay(db_session, str(project.id)).remaining_cents == 0


def _quilt_has(session: Session, project: Project) -> int:
    return quilt_events._replay(session, str(project.id)).remaining_cents


def test_a_budget_cut_while_limited_does_not_hide_later_spend_without_cash(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    _allow(db_session, admin, project, ["partner"])
    _cut(db_session, project, admin, 6_000)
    _allow(db_session, admin, project, ["partner", "vast"])
    assert _quilt_has(db_session, project) == 4_000
    _partner_spend(db_session, project, 3_000)
    assert _quilt_has(db_session, project) == 1_000


def test_a_cut_below_the_spend_and_a_later_grant_leave_what_krater_has(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    _partner_spend(db_session, project, 4_000)
    _cut(db_session, project, admin, 9_000)
    assert _quilt_has(db_session, project) == 0
    budget.add_entry(
        db_session,
        project=project,
        kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
        amount_cents=9_000,
        actor=admin,
        reason="More.",
    )
    quilt_events.sync_project(db_session, project)
    assert _quilt_has(db_session, project) == budget.remaining_cents(db_session, project) == 6_000


def test_small_changes_of_spend_without_cash_send_nothing(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=100_000)
    _partner_spend(db_session, project, 999)
    assert _budget_events(db_session, project) == [(BUDGET_COMMITTED, 100_000)]
    _partner_spend(db_session, project, 1_000)
    sent = [(BUDGET_COMMITTED, 100_000), (BUDGET_RELEASED, 1_000)]
    assert _budget_events(db_session, project) == sent
    _partner_spend(db_session, project, 999)
    assert _budget_events(db_session, project) == sent

    # A closed project never gets a commitment, only the release of its rest.
    projects.withdraw(db_session, admin, project=project, reason="Done.")
    before = _budget_events(db_session, project)
    _partner_spend(db_session, project, 500)
    assert _budget_events(db_session, project) == before


@pytest.mark.parametrize("dismiss", [False, True])
def test_the_commitment_is_right_at_once_after_an_admin_unblocks_a_project(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave, dismiss: bool
) -> None:
    project = _approved(db_session, member, reviewer, weave=weave, budget_cents=10_000)
    _partner_spend(db_session, project, 2_000)
    row = _rows(db_session, project)[-1]
    row.state = QuiltOutboxState.FAILED
    _partner_spend(db_session, project, 5_000)
    assert _rows(db_session, project)[-1] is row

    act = quilt_events.admin_dismiss if dismiss else quilt_events.admin_retry
    act(db_session, admin, row_id=row.id, reason="Decided.")
    assert _budget_events(db_session, project)[-1] == (BUDGET_RELEASED, 5_000 if dismiss else 3_000)
    assert _quilt_has(db_session, project) == 5_000


def test_the_outbox_row_is_part_of_the_callers_transaction(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="x", budget_requested_cents=5)
    nested = db_session.begin_nested()
    projects.submit(db_session, member, project=project, criteria_read=True)
    assert len(_rows(db_session, project)) == 1

    nested.rollback()

    assert _rows(db_session, project) == []
    db_session.refresh(project)
    assert project.status is ProjectStatus.DRAFT


def test_a_failed_submit_writes_nothing(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="", write_up="x", budget_requested_cents=5)
    with pytest.raises(ValidationFailed):
        projects.submit(db_session, member, project=project, criteria_read=True)

    assert _rows(db_session, project) == []


def test_sync_is_idempotent(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave=weave)
    _spend(db_session, project, 500)
    count = len(_rows(db_session, project))

    quilt_events.sync_project(db_session, project)
    quilt_events.sync_project(db_session, project)

    assert len(_rows(db_session, project)) == count


def test_backfill_enqueues_existing_projects_once(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor, weave
) -> None:
    draft = new_project(db_session, member, title="Draft", write_up="x", budget_requested_cents=5)
    completed = _approved(db_session, member, reviewer, budget_cents=100_000, weave=weave)
    _spend(db_session, completed, 40_000)
    projects.start_completion(db_session, member, project=completed)
    projects.submit_completion(db_session, member, project=completed)
    approve(db_session, reviewer, completed, weave=weave)
    pending = _submit(db_session, member, title="Pending")
    live_budget_ids = {row.id for row in _rows(db_session, completed) if row.type.startswith("budget.")}

    # As if these projects existed before the Quilt integration.
    db_session.execute(sa.delete(QuiltOutbox).where(QuiltOutbox.external_id.in_([str(completed.id), str(pending.id)])))

    assert quilt_events.backfill_all(db_session) == 5
    assert _rows(db_session, draft) == []
    assert [(row.type, row.payload.get("status")) for row in _rows(db_session, pending)] == [
        (SUBMISSION_CREATED, "pending_review")
    ]
    rows = _rows(db_session, completed)
    assert [row.type for row in rows] == [SUBMISSION_CREATED, BUDGET_COMMITTED, BUDGET_RELEASED, SPEND_RECORDED]
    assert rows[0].payload["status"] == "completed"
    assert rows[0].payload["requested_cents"] == 100_000
    assert [row.payload["amount_cents"] for row in rows[1:3]] == [100_000, 60_000]
    assert rows[3].payload["spent_cents_total"] == 40_000
    # The same ids the live path uses, so Quilt sees a duplicate, not a new event.
    assert {row.id for row in rows[1:3]} == live_budget_ids

    assert quilt_events.backfill_all(db_session) == 0


# --------------------------------------------------------------------------------------------------
# Admin: overview, Retry, Dismiss
# --------------------------------------------------------------------------------------------------


def _failed_row(session: Session, member: Actor, *, status: int = 409, error: str = "submission_exists") -> QuiltOutbox:
    """The project's `submission.created`, refused by Quilt. By default for a submission Quilt has already, which an
    admin may dismiss."""
    project = _submit(session, member)
    [row] = _rows(session, project)
    row.state = QuiltOutboxState.FAILED
    row.last_status = status
    row.last_error = error
    session.flush()
    return row


def test_a_submission_quilt_never_took_cannot_be_dismissed(db_session: Session, member: Actor, admin: Actor) -> None:
    row = _failed_row(db_session, member, status=422, error="invalid_event")

    assert not quilt_events.can_dismiss(row)
    with pytest.raises(InvalidState, match="Fix what Quilt refused, then retry it"):
        quilt_events.admin_dismiss(db_session, admin, row_id=row.id, reason="Not needed.")
    assert row.state is QuiltOutboxState.FAILED
    assert row.id not in quilt_events.delivery_overview(db_session, admin).dismissable

    # Retrying it is still allowed.
    quilt_events.admin_retry(db_session, admin, row_id=row.id, reason="Fixed in Quilt.")
    assert row.state is QuiltOutboxState.PENDING


def test_a_submission_quilt_has_already_can_be_dismissed(db_session: Session, member: Actor, admin: Actor) -> None:
    row = _failed_row(db_session, member)

    assert quilt_events.can_dismiss(row)
    assert row.id in quilt_events.delivery_overview(db_session, admin).dismissable


def test_the_overview_lists_a_row_stuck_on_a_setup_error(db_session: Session, member: Actor, admin: Actor) -> None:
    [row] = _rows(db_session, _submit(db_session, member))
    row.first_attempted_at, row.last_status, row.last_error = datetime.now(UTC), 403, "unknown_client"
    db_session.flush()

    assert row.attempts == 0
    assert row in quilt_events.delivery_overview(db_session, admin).retrying


def test_only_an_admin_sees_the_delivery_overview(db_session: Session, member: Actor, reviewer: Actor) -> None:
    with pytest.raises(NotAllowed):
        quilt_events.delivery_overview(db_session, reviewer)


def test_the_overview_lists_failed_and_retrying_rows(db_session: Session, member: Actor, admin: Actor) -> None:
    failed = _failed_row(db_session, member)
    retrying = _rows(db_session, _submit(db_session, member, title="Other"))[0]
    retrying.attempts = 2
    db_session.flush()

    overview = quilt_events.delivery_overview(db_session, admin)

    assert failed in overview.failed
    assert retrying in overview.retrying
    assert overview.pending_count >= 1


def test_admin_retry_puts_a_failed_row_back_and_audits_it(db_session: Session, member: Actor, admin: Actor) -> None:
    row = _failed_row(db_session, member)

    quilt_events.admin_retry(db_session, admin, row_id=row.id, reason="Fixed in Quilt.")

    assert row.state is QuiltOutboxState.PENDING
    assert row.next_attempt_at is None
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "quilt_event_retry")).one()
    assert event.payload["event_id"] == str(row.id)
    assert event.project_id == uuid.UUID(row.external_id)
    assert event.reason == "Fixed in Quilt."


def test_admin_dismiss_skips_a_row_and_audits_it(db_session: Session, member: Actor, admin: Actor) -> None:
    row = _failed_row(db_session, member)

    quilt_events.admin_dismiss(db_session, admin, row_id=row.id, reason="Not needed.")

    assert row.state is QuiltOutboxState.SKIPPED
    assert db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "quilt_event_dismiss")).one()


def test_admin_actions_need_an_admin_a_reason_and_the_right_state(
    db_session: Session, member: Actor, reviewer: Actor, admin: Actor
) -> None:
    row = _failed_row(db_session, member)

    with pytest.raises(NotAllowed):
        quilt_events.admin_retry(db_session, reviewer, row_id=row.id, reason="x")
    with pytest.raises(NotAllowed):
        quilt_events.admin_dismiss(db_session, reviewer, row_id=row.id, reason="x")
    with pytest.raises(ValidationFailed):
        quilt_events.admin_retry(db_session, admin, row_id=row.id, reason=" ")

    quilt_events.admin_dismiss(db_session, admin, row_id=row.id, reason="x")
    with pytest.raises(InvalidState):
        quilt_events.admin_retry(db_session, admin, row_id=row.id, reason="x")
    with pytest.raises(InvalidState):
        quilt_events.admin_dismiss(db_session, admin, row_id=row.id, reason="x")
