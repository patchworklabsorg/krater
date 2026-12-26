"""The funder packet (`krater.services.funder_packet`): the list an admin picks from, what a funder sees of the
projects they pick, and the audit of every export."""

from __future__ import annotations

import dataclasses

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, GalleryMinorNames, ProjectStatus, ReviewDecision, ReviewSource
from krater.services import funder_packet, projects, site_settings
from krater.services.actor import GROUP_MEMBER, Actor
from krater.services.errors import FunderPacketUnavailable, NotAllowed, ValidationFailed
from krater.weave import StubWeaveClient, WeaveUnavailableError
from tests.factories import estimate, new_project
from tests.services.conftest import add_to_team


class _DownWeave:
    """A Weave that can't be reached."""

    def get_user(self, sub: str, *, fresh: bool = False):
        raise WeaveUnavailableError("down")


@pytest.fixture
def lead(make_actor, weave: StubWeaveClient) -> Actor:
    actor = make_actor(groups=frozenset({GROUP_MEMBER}), display_name="Ada Lead", email="ada@example.com")
    weave.set_us_resident(actor.user.weave_sub, True)
    weave.set_minor(actor.user.weave_sub, False)
    return actor


@pytest.fixture
def builder(make_actor, weave: StubWeaveClient) -> Actor:
    actor = make_actor(groups=frozenset({GROUP_MEMBER}), display_name="Bea Builder")
    weave.set_us_resident(actor.user.weave_sub, True)
    weave.set_minor(actor.user.weave_sub, False)
    return actor


def _draft(db_session: Session, lead: Actor, *team: Actor, title: str = "Rover", **fields):
    project = new_project(db_session, lead, title=title, write_up="A rover.", budget_requested_cents=1_000, **fields)
    for member in team:
        add_to_team(db_session, project, member)
    return project


def _submitted(db_session: Session, lead: Actor, *team: Actor, **fields):
    return projects.submit(db_session, lead, project=_draft(db_session, lead, *team, **fields), criteria_read=True)


def _approved(db_session: Session, weave, reviewer: Actor, lead: Actor, *team: Actor, **fields):
    project = _submitted(db_session, lead, *team, **fields)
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


def test_the_admin_picks_from_every_project_whatever_its_status(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    approved = _approved(db_session, weave, reviewer, lead, title="Approved one")
    pending = _submitted(db_session, lead, title="Pending one")
    draft = _draft(db_session, lead, title="Draft one")

    found = {row.project_id: row for row in funder_packet.candidates(db_session, weave, admin)}

    # One transaction gives every row the same `created_at`, so the newest-first order isn't checked here.
    assert set(found) == {draft.id, pending.id, approved.id}
    assert found[draft.id].status_label == "Draft, not submitted"
    assert found[pending.id].status_label == "Waiting for review"
    assert (found[approved.id].status_label, found[approved.id].granted_cents) == ("Approved", 1_000)
    assert all(row.residency.all_residents for row in found.values())


def test_every_status_has_a_label() -> None:
    assert set(funder_packet.STATUS_LABELS) == set(ProjectStatus)


def test_the_list_says_when_a_team_is_not_all_us_residents(
    db_session: Session, weave, admin: Actor, lead: Actor, builder: Actor
) -> None:
    weave.set_us_resident(builder.user.weave_sub, None)
    _submitted(db_session, lead, builder)

    [row] = funder_packet.candidates(db_session, weave, admin)

    assert not row.residency.all_residents
    assert [member.user.id for member in row.residency.others] == [builder.user.id]


def test_the_list_still_shows_every_project_when_weave_is_down(db_session: Session, admin: Actor, lead: Actor) -> None:
    project = _submitted(db_session, lead)

    [row] = funder_packet.candidates(db_session, _DownWeave(), admin)

    assert row.project_id == project.id
    assert row.residency is None


def test_the_packet_holds_exactly_the_chosen_projects(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor, builder: Actor
) -> None:
    project = _approved(
        db_session,
        weave,
        reviewer,
        lead,
        builder,
        summary="Maps caves.",
        compute_use="Training a mapping model.",
        budget_estimate=estimate(1_000, name="RTX4090", hours=12.0),
    )
    _approved(db_session, weave, reviewer, lead, title="Not chosen")

    packet = funder_packet.build(db_session, weave, admin, project_ids=[project.id])

    assert packet.funder == "ospool"
    [row] = packet.rows
    assert row.project_id == project.id
    assert (row.title, row.summary, row.compute_use) == ("Rover", "Maps caves.", "Training a mapping model.")
    assert row.status is ProjectStatus.APPROVED
    assert row.gpu.text == "1× RTX4090 for 12 hours (12 GPU-hours), interruptible"
    # Compute asks go as hardware and hours: the packet holds no dollar amounts.
    assert not any("cents" in field.name for field in dataclasses.fields(row))
    assert row.team_names == ["Ada Lead", "Bea Builder"]
    assert (row.unnamed, row.team_size) == (0, 2)
    assert row.all_us_residents


@pytest.mark.parametrize("status", list(ProjectStatus))
def test_a_project_in_any_status_can_be_sent(
    db_session: Session, weave, admin: Actor, lead: Actor, status: ProjectStatus
) -> None:
    project = _submitted(db_session, lead)
    project.status = status
    db_session.flush()

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.status is status
    assert row.status_label == funder_packet.STATUS_LABELS[status]


def test_a_team_that_is_not_all_us_residents_can_be_sent_and_says_so(
    db_session: Session, weave, admin: Actor, lead: Actor, builder: Actor
) -> None:
    weave.set_us_resident(builder.user.weave_sub, False)
    project = _submitted(db_session, lead, builder)

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert not row.all_us_residents


def test_the_packet_holds_no_emails_or_patchwork_ids(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    shared = repr(dataclasses.asdict(row))
    assert "ada@example.com" not in shared
    assert lead.user.weave_sub not in shared


def test_an_approved_project_shows_what_was_approved_not_a_pending_amendment(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)
    amendment = projects.start_amendment(db_session, lead, project=project)
    projects.update_draft(db_session, lead, project=project, budget_estimate=estimate(5_000, name="A100", hours=50.0))
    assert amendment.budget_estimate["accelerator_name"] == "A100"

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.gpu is not None and row.gpu.name == "RTX4090"


@pytest.mark.parametrize(
    ("setting", "names", "unnamed"),
    [
        (GalleryMinorNames.FULL, ["Ada Lead", "Bea Builder"], 0),
        (GalleryMinorNames.FIRST, ["Ada Lead", "Bea"], 0),
        (GalleryMinorNames.HIDDEN, ["Ada Lead"], 1),
    ],
)
def test_minors_are_named_as_the_admin_picks_for_the_export(
    db_session: Session,
    weave,
    admin: Actor,
    reviewer: Actor,
    lead: Actor,
    builder: Actor,
    setting: GalleryMinorNames,
    names: list[str],
    unnamed: int,
) -> None:
    weave.set_minor(builder.user.weave_sub, True)
    weave.set_guardian_verified(builder.user.weave_sub, True)
    project = _approved(db_session, weave, reviewer, lead, builder)

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id], minor_names=setting).rows

    assert (row.team_names, row.unnamed) == (names, unnamed)


def test_minors_are_named_in_full_by_default_whatever_the_gallery_says(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor, builder: Actor
) -> None:
    weave.set_minor(builder.user.weave_sub, True)
    weave.set_guardian_verified(builder.user.weave_sub, True)
    project = _approved(db_session, weave, reviewer, lead, builder)
    site_settings.set_gallery_minor_names(db_session, admin, value=GalleryMinorNames.HIDDEN.value, reason="Test")

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert (row.team_names, row.unnamed) == (["Ada Lead", "Bea Builder"], 0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("", GalleryMinorNames.FULL), (None, GalleryMinorNames.FULL), ("first", GalleryMinorNames.FIRST)],
)
def test_the_names_choice_is_parsed(value: str | None, expected: GalleryMinorNames) -> None:
    assert funder_packet.parse_minor_names(value) is expected


def test_an_unknown_names_choice_is_refused() -> None:
    with pytest.raises(ValidationFailed):
        funder_packet.parse_minor_names("nickname")


def test_only_an_admin_may_list_or_build(db_session: Session, weave, reviewer: Actor) -> None:
    with pytest.raises(NotAllowed):
        funder_packet.candidates(db_session, weave, reviewer)
    with pytest.raises(NotAllowed):
        funder_packet.build(db_session, weave, reviewer, project_ids=[])


def test_the_packet_fails_closed_when_weave_is_down(db_session: Session, admin: Actor, lead: Actor) -> None:
    project = _submitted(db_session, lead)

    with pytest.raises(FunderPacketUnavailable):
        funder_packet.build(db_session, _DownWeave(), admin, project_ids=[project.id])


def test_an_export_is_audited_with_its_projects(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)
    packet = funder_packet.build(db_session, weave, admin, project_ids=[project.id])

    funder_packet.record_export(db_session, admin, packet)

    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == funder_packet.AUDIT_EXPORT)).one()
    assert event.actor_id == admin.user.id
    assert event.payload == {
        "funder": "ospool",
        "format": "pdf",
        "project_ids": [str(project.id)],
        "fields": list(funder_packet.DEFAULT_FIELDS),
        "minor_names": "full",
    }


def test_an_empty_packet_is_refused(db_session: Session, weave, admin: Actor) -> None:
    empty = funder_packet.build(db_session, weave, admin, project_ids=[])

    with pytest.raises(ValidationFailed):
        funder_packet.record_export(db_session, admin, empty)
    assert (
        db_session.scalar(
            sa.select(sa.func.count()).select_from(AuditEvent).where(AuditEvent.action == funder_packet.AUDIT_EXPORT)
        )
        == 0
    )


def test_only_an_admin_may_record_an_export(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)
    packet = funder_packet.build(db_session, weave, admin, project_ids=[project.id])

    with pytest.raises(NotAllowed):
        funder_packet.record_export(db_session, reviewer, packet)


# -- Which fields --------------------------------------------------------------------------------------------------


def test_the_usual_fields_are_ticked_and_the_teams_other_answers_are_not() -> None:
    assert funder_packet.DEFAULT_FIELDS == (
        "summary",
        "compute_use",
        "training_data",
        "status",
        "gpu",
        "team",
        "residency",
        "ospool_usage",
        "ospool_notes",
    )
    unticked = set(funder_packet.FIELD_KEYS) - set(funder_packet.DEFAULT_FIELDS)
    assert unticked == {"write_up", "experience", "affiliation", "open_source", "repo_url", "full_estimate"}


def test_the_packet_keeps_the_ticked_fields_in_order(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)

    packet = funder_packet.build(db_session, weave, admin, project_ids=[project.id], fields=["team", "write_up"])

    assert packet.fields == ("write_up", "team")


def test_an_unknown_field_is_refused(db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor) -> None:
    project = _approved(db_session, weave, reviewer, lead)

    with pytest.raises(ValidationFailed):
        funder_packet.build(db_session, weave, admin, project_ids=[project.id], fields=["summary", "email"])


def test_without_team_or_residency_weave_isnt_asked(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)

    packet = funder_packet.build(db_session, _DownWeave(), admin, project_ids=[project.id], fields=["summary"])

    [row] = packet.rows
    assert row.team_names == []
    for field in ("residency", "team"):
        with pytest.raises(FunderPacketUnavailable):
            funder_packet.build(db_session, _DownWeave(), admin, project_ids=[project.id], fields=[field])


def test_the_opt_in_answers_come_from_the_application(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(
        db_session,
        weave,
        reviewer,
        lead,
        affiliation="contest",
        affiliation_detail="Example Robotics Cup",
        open_source_blocked=True,
        open_source_obstacles="The cup keeps entries private.",
        repo_url="https://github.com/ada/rover",
    )

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id], fields=["write_up"]).rows

    assert row.write_up == "A rover."
    assert row.experience == "I build robots."
    assert row.affiliation == "A contest: Example Robotics Cup"
    assert row.open_source == "Something might stop it: The cup keeps entries private."
    assert row.repo_url == "https://github.com/ada/rover"
    assert row.full_gpu is not None


def test_a_held_project_says_so_in_its_status(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    from krater.models import FundingHold

    project = _approved(db_session, weave, reviewer, lead)
    project.funding_hold = FundingHold.AWAITING_THIRD_PARTY_REVIEW

    [row] = funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows

    assert row.status_label == "Approved, awaiting 3rd party review"


def test_a_cpu_only_estimate_reads_as_cores_not_a_card() -> None:
    gpu = funder_packet._gpu(
        {"accelerator_name": "CPU only", "accelerator_count": 1, "cpu_cores": 16, "hours": 40, "basis": "on_demand"}
    )

    assert gpu is not None and gpu.text == "CPU only, 16 cores for 40 hours (640 core-hours), on-demand"


def test_several_gpus_give_the_total_gpu_hours() -> None:
    gpu = funder_packet.GpuEstimate(count=2, name="A100", hours=1.0, interruptible=False)

    assert gpu.text == "2× A100 for 1 hour (2 GPU-hours), on-demand"


def test_the_packet_carries_the_notes_for_ospool_and_never_the_internal_ones(
    db_session: Session, weave, admin: Actor, reviewer: Actor, lead: Actor
) -> None:
    project = _approved(db_session, weave, reviewer, lead)
    project.reviewer_notes = "Internal: watch the budget."
    project.ospool_notes = "A strong, careful team."
    db_session.flush()

    packet = funder_packet.build(db_session, weave, admin, project_ids=[project.id])

    [row] = packet.rows
    assert row.ospool_notes == "A strong, careful team."
    assert "watch the budget" not in repr(row)
