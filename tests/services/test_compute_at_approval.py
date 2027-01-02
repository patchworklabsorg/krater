"""Choosing where a project's jobs run as part of approving it (`provider_settings.choose_at_approval`)."""

from __future__ import annotations

from datetime import date

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import (
    ApprovalPolicy,
    ApprovalStage,
    AuditEvent,
    OspoolGrant,
    Project,
    ProjectStatus,
    QuiltOutbox,
    ReviewDecision,
    ReviewSource,
)
from krater.services import projects, provider_settings, slack_notify, slack_reviews
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import NotAllowed, ValidationFailed
from krater.services.quilt_events import BUDGET_COMMITTED, BUDGET_RELEASED
from krater.slack.fake import FakeSlackClient
from tests.factories import any_provider, approve, submitted_project


@pytest.fixture(autouse=True)
def compute(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda", "partner"])


@pytest.fixture
def both(make_actor) -> Actor:
    """An admin who is a reviewer too."""
    return make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER, GROUP_ADMIN}))


def _review(session, actor, project, weave, names, *, decision=ReviewDecision.APPROVE, **fields) -> None:
    projects.record_review(
        session,
        actor,
        revision=project.current_revision,
        decision=decision,
        source=ReviewSource.WEB,
        weave_client=weave,
        compute_providers=names,
        **fields,
    )


def _decide(session, admin, project, weave, names, *, decision=ReviewDecision.APPROVE) -> None:
    projects.admin_decide(
        session,
        admin,
        revision=project.current_revision,
        decision=decision,
        reason="ok",
        weave_client=weave,
        compute_providers=names,
    )


def _usable(session: Session, weave, project: Project) -> list[str]:
    return [choice.name for choice in provider_settings.usable(session, weave, project)]


def _choices(session: Session, project: Project) -> list[AuditEvent]:
    return list(
        session.scalars(
            sa.select(AuditEvent).where(
                AuditEvent.project_id == project.id, AuditEvent.action == provider_settings.AUDIT_ALLOWED
            )
        )
    )


def test_an_admins_approval_chooses_where_the_jobs_run(db_session, member, both, weave) -> None:
    project = submitted_project(db_session, member)
    _review(db_session, both, project, weave, ["partner", "lambda"])

    assert project.status is ProjectStatus.APPROVED
    assert project.approved_revision_id == project.current_revision_id
    assert provider_settings.allowed_for(db_session, project) == ["lambda", "partner"]
    assert _usable(db_session, weave, project) == ["lambda", "partner"]
    assert not provider_settings.needs_source(db_session, project)
    [event] = _choices(db_session, project)
    assert (event.actor_sub, event.reason) == (both.user.weave_sub, provider_settings.CHOSEN_AT_APPROVAL)
    assert event.payload == {"before": None, "after": ["lambda", "partner"]}


def test_an_override_chooses_too(db_session, member, admin, weave) -> None:
    project = submitted_project(db_session, member)
    _decide(db_session, admin, project, weave, ["vast"])

    assert project.status is ProjectStatus.APPROVED
    assert _usable(db_session, weave, project) == ["vast"]


def test_a_reviewers_approval_leaves_the_project_waiting_for_an_admin(
    db_session, member, reviewer, admin, weave
) -> None:
    project = approve(db_session, reviewer, submitted_project(db_session, member), weave)

    assert project.status is ProjectStatus.APPROVED
    assert provider_settings.allowed_for(db_session, project) == []
    assert _choices(db_session, project) == []  # no admin changed anything
    assert provider_settings.needs_source(db_session, project)
    assert provider_settings.without_source(db_session) == [project]
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.resolve(db_session, weave, project, None)
    assert refused.value.errors == {"provider": provider_settings.NOWHERE}

    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Small job.")

    assert provider_settings.resolve(db_session, weave, project, None).name == "vast"
    assert not provider_settings.needs_source(db_session, project)
    assert provider_settings.without_source(db_session) == []


@pytest.mark.parametrize("decide", [_review, _decide])
def test_an_admin_who_is_asked_has_to_tick_one(db_session, member, both, weave, decide) -> None:
    project = submitted_project(db_session, member)
    for names in ([], ["nowhere"]):
        with pytest.raises(ValidationFailed) as refused:
            decide(db_session, both, project, weave, names)
        assert list(refused.value.errors) == ["compute_providers"]

    assert project.status is ProjectStatus.PENDING_REVIEW
    assert project.current_revision.reviews == []


def test_only_an_admin_chooses(db_session, member, reviewer, weave) -> None:
    project = submitted_project(db_session, member)
    with pytest.raises(NotAllowed):
        _review(db_session, reviewer, project, weave, ["partner"])
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_a_rejection_chooses_nothing(db_session, member, both, weave) -> None:
    project = submitted_project(db_session, member)
    with pytest.raises(ValidationFailed):
        _review(db_session, both, project, weave, ["vast"], decision=ReviewDecision.REJECT, reason="No.")


@pytest.mark.parametrize("admin_first", [True, False])
def test_the_choice_counts_whichever_approval_comes_last(
    db_session, member, both, reviewer, weave, admin_first: bool
) -> None:
    db_session.add(ApprovalPolicy(stage=ApprovalStage.PROPOSAL, min_approvals=2))
    db_session.flush()
    project = submitted_project(db_session, member)
    steps = [(both, ["lambda"]), (reviewer, None)]
    for actor, names in steps if admin_first else reversed(steps):
        assert project.status is ProjectStatus.PENDING_REVIEW
        _review(db_session, actor, project, weave, names)

    assert project.status is ProjectStatus.APPROVED
    assert provider_settings.allowed_for(db_session, project) == ["lambda"]


def test_a_list_set_before_the_approval_is_kept(db_session, member, reviewer, admin, weave) -> None:
    project = submitted_project(db_session, member)
    provider_settings.set_allowed(db_session, admin, project, ["partner"], reason="For a pilot.")
    approve(db_session, reviewer, project, weave)
    assert provider_settings.allowed_for(db_session, project) == ["partner"]


def test_an_amendment_of_an_older_project_changes_nothing(db_session, member, reviewer, both, weave) -> None:
    project = approve(db_session, reviewer, submitted_project(db_session, member), weave)
    any_provider(db_session, project)  # as approved before an admin had to choose
    assert not provider_settings.needs_source(db_session, project)

    projects.start_amendment(db_session, member, project=project)
    projects.submit(db_session, member, project=project, criteria_read=True)
    with pytest.raises(ValidationFailed):
        _review(db_session, both, project, weave, ["vast"])
    approve(db_session, reviewer, project, weave)

    assert provider_settings.allowed_for(db_session, project) is None
    assert _usable(db_session, weave, project) == ["vast", "lambda"]


def test_a_project_that_a_partner_grant_funds_needs_no_choice(db_session, member, reviewer, admin, weave) -> None:
    project = approve(db_session, reviewer, submitted_project(db_session, member), weave)
    assert provider_settings.needs_source(db_session, project)
    db_session.add(
        OspoolGrant(
            project_id=project.id,
            ospool_project_name="Patchwork_Rover",
            counted_from=date(2027, 1, 1),
            gpu_name="RTX 3090",
            actor_id=admin.user.id,
            reason="Their grant.",
        )
    )
    db_session.flush()

    assert not provider_settings.needs_source(db_session, project)
    assert provider_settings.without_source(db_session) == []
    assert provider_settings.offered_at_approval(db_session, project) == []


def test_the_review_message_says_where_to_choose_for_a_proposal_only(db_session, member, reviewer, weave) -> None:
    def note() -> str:
        blocks, _ = slack_notify._review_message(project, project.current_revision)
        return str(blocks)

    project = submitted_project(db_session, member)
    assert "An admin chooses where its jobs run there too" in note()
    approve(db_session, reviewer, project, weave)
    projects.start_amendment(db_session, member, project=project)
    assert "grants the amount asked for" in note()
    assert "where its jobs run" not in note()


def test_nothing_is_asked_while_compute_is_off(db_session, member, reviewer, weave, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_providers", [])
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    project = submitted_project(db_session, member)
    assert provider_settings.offered_at_approval(db_session, project) == []
    approve(db_session, reviewer, project, weave)
    assert not provider_settings.needs_source(db_session, project)
    assert provider_settings.without_source(db_session) == []

    monkeypatch.setattr(get_settings(), "compute_providers", ["vast"])
    assert provider_settings.without_source(db_session) == [project]


def test_an_unchosen_project_keeps_its_money_set_aside_in_quilt(db_session, member, reviewer, admin, weave) -> None:
    def sent() -> list[tuple[str, int]]:
        rows = db_session.scalars(
            sa.select(QuiltOutbox)
            .where(QuiltOutbox.type.in_((BUDGET_COMMITTED, BUDGET_RELEASED)))
            .order_by(QuiltOutbox.seq)
        )
        return [(row.type, row.payload["amount_cents"]) for row in rows]

    project = approve(db_session, reviewer, submitted_project(db_session, member), weave)
    assert sent() == [(BUDGET_COMMITTED, 1_000)]

    provider_settings.set_allowed(db_session, admin, project, ["partner"], reason="Free machines.")
    assert sent() == [(BUDGET_COMMITTED, 1_000), (BUDGET_RELEASED, 1_000)]


def test_a_slack_approval_counts_and_says_an_admin_must_choose(db_session, member, reviewer, weave) -> None:
    reviewer.user.slack_user_id, member.user.slack_user_id = "U_REVIEWER", "U_LEAD"
    project = submitted_project(db_session, member)
    slack = FakeSlackClient()
    slack_notify.notify_revision_submitted(
        db_session, slack, weave, revision=project.current_revision, feed_channel_id=None
    )
    db_session.commit()

    slack_reviews.process_approve(
        db_session,
        slack,
        weave,
        revision_id=project.current_revision_id,
        slack_user_id="U_REVIEWER",
        response_url="https://hooks.example/1",
    )

    assert project.status is ProjectStatus.APPROVED
    told = [m["text"] for m in slack.messages.values() if slack_notify.NO_SOURCE in m["text"]]
    assert len(told) == 2  # the reviewers' channel and the team's
    assert not any(name in text for text in told for name in ("Vast", "Lambda", "Partner"))
