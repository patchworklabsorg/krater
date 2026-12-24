"""Partners' reports: contacts, what each group reads, and the approval (`krater.services.partner_reports`)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    AuditEvent,
    ComputeInstance,
    MonthlyReport,
    OspoolGrant,
    PartnerAssignment,
    PartnerContact,
    PartnerMachine,
    PartnerReportState,
    ProjectStatus,
)
from krater.services import partner_reports, site_settings
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.report_blocks import Month, digest
from tests.factories import approved_project
from tests.services.conftest import PROFILES
from tests.services.reports_support import (
    BASE_URL,
    JANUARY,
    SENDING,
    admins_tests,
    age,
    at,
    complete,
    ospool_use,
    rental,
    together,
    words,
)

SITE, OTHER = "PTN-1234", "PTN-9876"


@pytest.fixture
def admin(make_actor) -> Actor:
    return make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))


@pytest.fixture
def lead(make_actor) -> Actor:
    return make_actor(groups=frozenset({GROUP_MEMBER}), display_name="Lee Lead")


@pytest.fixture
def projects(db_session: Session, weave, make_actor, lead: Actor):
    reviewer = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    return [
        age(db_session, approved_project(db_session, weave, reviewer, lead, title=title, summary=f"{title} summary."))
        for title in ("Alpha", "Beta", "Gamma")
    ]


@pytest.fixture
def lending(db_session: Session, admin: Actor, projects):
    """Alpha and Beta ran on the site, Beta on the other site, Gamma on OSPool."""
    alpha, beta, gamma = projects
    rental(db_session, alpha, at(5), provider="partner", machine=f"{SITE}/m-1", hours=3, gpus=2)
    rental(db_session, beta, at(9), provider="partner", machine=f"{SITE}/m-2", hours=1.5)
    rental(db_session, beta, at(9), provider="partner", machine=f"{OTHER}/m-1", hours=100)
    rental(db_session, alpha, at(9), provider="vast", hours=50)
    rental(db_session, alpha, at(9, 12, 2026), provider="partner", machine=f"{SITE}/m-1", hours=4)
    ospool_use(db_session, gamma, admin.user, {date(2027, 1, 31): (7, 20), date(2027, 2, 1): (99, 99)})
    return projects


def _save(session: Session, actor: Actor, ticked=(), *, source: str = SITE, note: str = "", month: Month = JANUARY):
    ids = {project.id for project in ticked}
    return partner_reports.save(
        session, actor, source=source, month=month, project_ids=ids, note=note, base_url=BASE_URL, now=SENDING
    )


def _approve(session: Session, actor: Actor, row, read: str | None = None):
    read = digest(row.subject, row.blocks) if read is None else read
    return partner_reports.approve(session, actor, source=row.source, month=JANUARY, read=read, now=SENDING)


def _ready(session: Session, admin: Actor, source: str = SITE) -> PartnerContact:
    site_settings.set_monthly_reports(session, admin, enabled={"partner_reports_enabled"}, reason="Go.")
    return partner_reports.add_contact(session, admin, source=source, email="Lab@Example.org ")


# -- What a group reads ------------------------------------------------------------------------------------------


def test_a_group_reads_only_about_the_compute_it_lent(db_session: Session, admin: Actor, lending) -> None:
    text = words(_save(db_session, admin, lending[:2]).blocks)

    assert "GPU-hours: 7.5" in text
    assert "Jobs: 2" in text
    assert "Projects: 2" in text
    assert "In December 2026: 4.0 GPU-hours in 1 job" in text
    assert "Alpha: Alpha summary." in text and "Beta: Beta summary." in text
    for other in (OTHER, SITE, "OSPool", "partner", "$", "Vast", "Gamma"):
        assert other.lower() not in text.lower()


def test_the_ospool_reads_its_own_hours(db_session: Session, admin: Actor, lending) -> None:
    text = words(_save(db_session, admin, source="ospool").blocks)

    assert "GPU-hours: 7.0\nCPU core-hours: 20.0\nJobs: 2\nProjects: 1" in text
    assert "Gamma" not in text  # counted, and not named until an admin ticks it
    assert "PTN-" not in text and "$" not in text


def test_each_project_shows_its_hours_by_kind_of_gpu(db_session: Session, admin: Actor, lending) -> None:
    alpha, beta, _ = lending
    rental(db_session, alpha, at(20), provider="partner", machine=f"{SITE}/m-3", hours=2, gpu="A100 SXM4")

    text = words(_save(db_session, admin, [alpha, beta]).blocks)

    assert "Alpha: 8.0 GPU-hours (6.0 on RTX 4090, 2.0 on A100 SXM4), 2 jobs\n" in text
    assert "Beta: 1.5 GPU-hours on RTX 4090, 1 job\n" in text


def test_projects_not_ticked_are_counted_together_and_not_named(db_session: Session, admin: Actor, lending) -> None:
    text = words(_save(db_session, admin, lending[1:2]).blocks)
    assert "Beta: 1.5 GPU-hours on RTX 4090, 1 job\n1 other project: 6.0 GPU-hours on RTX 4090, 1 job\n" in text
    assert "Alpha" not in text

    text = words(_save(db_session, admin).blocks)
    assert "2 projects: 7.5 GPU-hours on RTX 4090, 2 jobs\n" in text
    assert "Alpha" not in text and "Beta" not in text


def test_a_job_that_moved_between_machines_is_one_job(db_session: Session, admin: Actor, projects) -> None:
    job = rental(db_session, projects[0], at(5), provider="partner", machine=f"{SITE}/m-1", hours=1)
    second = rental(db_session, projects[0], at(6), provider="partner", machine=f"{SITE}/m-2", hours=2)
    moved = db_session.scalars(sa.select(ComputeInstance).where(ComputeInstance.job_id == second.id)).one()
    moved.job_id, moved.attempt = job.id, 2
    db_session.flush()

    assert "Alpha: 3.0 GPU-hours on RTX 4090, 1 job\n" in words(_save(db_session, admin, projects).blocks)


def test_a_cluster_job_is_one_job_with_the_hours_of_all_its_machines(
    db_session: Session, admin: Actor, projects
) -> None:
    machines = [
        rental(db_session, projects[0], at(5), provider="partner", machine=f"{SITE}/m-{n}", hours=3, gpus=2, gpu=gpu)
        for n, gpu in enumerate(("RTX 4090", "RTX 4090", "A100 SXM4"))
    ]
    together(db_session, *machines)

    text = words(_save(db_session, admin, projects).blocks)

    assert "GPU-hours: 18.0\nJobs: 1\nProjects: 1\n" in text
    assert "Alpha: 18.0 GPU-hours (12.0 on RTX 4090, 6.0 on A100 SXM4), 1 job\n" in text


def test_admins_test_runs_are_left_out(db_session: Session, admin: Actor, projects) -> None:
    tests = admins_tests(db_session, admin.user)
    rental(db_session, tests, at(5), provider="partner", machine=f"{SITE}/m-1", hours=3)
    ospool_use(db_session, tests, admin.user, {date(2027, 1, 5): (7, 20)})
    _ready(db_session, admin)

    for source in (SITE, "ospool"):
        lent = partner_reports.lent(db_session, source, JANUARY)
        assert not lent.used and lent.projects == ()
    assert partner_reports.to_approve(db_session, JANUARY) == []

    rental(db_session, projects[0], at(5), provider="partner", machine=f"{SITE}/m-1", hours=1)
    text = words(_save(db_session, admin, [tests, projects[0]]).blocks)
    assert "GPU-hours: 1.0\nJobs: 1\nProjects: 1\n" in text and "Admin test runs" not in text


def test_the_ospool_is_never_told_a_gpu_model(db_session: Session, admin: Actor, lending) -> None:
    grant = db_session.scalars(sa.select(OspoolGrant)).one()
    days = {day.day: day for day in grant.usage_days}
    text = words(_save(db_session, admin, lending, source="ospool").blocks)
    assert "Gamma: 7.0 GPU-hours, 20.0 CPU core-hours, 2 jobs\n" in text  # imported before the CPU-only part was read
    assert "doesn't say which GPU model" in text
    assert "4090" not in text

    days[date(2027, 1, 31)].cpu_core_hours = Decimal(5)
    db_session.flush()
    text = words(_save(db_session, admin, lending, source="ospool").blocks)
    assert "Gamma: 7.0 GPU-hours, 20.0 CPU core-hours (5.0 in jobs with no GPU), 2 jobs\n" in text


def test_a_completed_project_links_to_its_gallery_post(db_session: Session, admin: Actor, lending) -> None:
    alpha, beta, _ = lending
    complete(db_session, alpha, at(28))

    row = _save(db_session, admin, [alpha, beta])

    text = words(row.blocks)
    assert "were completed in January 2027." in text
    assert f"Alpha: Alpha summary.\nSee Alpha in our gallery\n{BASE_URL}/gallery/{alpha.id}\n" in text
    assert text.count("Alpha summary.") == 1  # not again under the other projects
    assert text.count("/gallery/") == 1


def test_a_project_completed_after_it_used_the_compute_counts(db_session: Session, admin: Actor, projects) -> None:
    """It ran in November and was completed in January, when nothing ran on the group's compute."""
    alpha, beta, _ = projects
    rental(db_session, alpha, at(9, 11, 2026), provider="partner", machine=f"{SITE}/m-1", hours=4)
    complete(db_session, alpha, at(28))
    _ready(db_session, admin)

    assert partner_reports.to_approve(db_session, JANUARY) == [SITE]
    text = words(_save(db_session, admin, [alpha, beta]).blocks)
    assert "No Ganymede project ran on your compute in January 2027." in text
    assert f"/gallery/{alpha.id}" in text
    assert "Compute by project" not in text


def test_only_projects_completed_that_month_on_their_compute_are_listed(
    db_session: Session, admin: Actor, lending
) -> None:
    alpha, beta, gamma = lending
    complete(db_session, alpha, at(1, 2))  # a month later
    complete(db_session, beta, at(28)).status = ProjectStatus.WITHDRAWN
    complete(db_session, gamma, at(28))  # never ran on the site
    db_session.flush()

    text = words(_save(db_session, admin, lending).blocks)

    assert "Completed projects" not in text and "/gallery/" not in text and "Gamma" not in text
    assert partner_reports.lent(db_session, "ospool", JANUARY).completed == (gamma,)
    assert partner_reports.lent(db_session, OTHER, JANUARY).completed == ()


def test_a_completed_project_that_isnt_ticked_isnt_named(db_session: Session, admin: Actor, lending) -> None:
    complete(db_session, lending[0], at(28))

    text = words(_save(db_session, admin, lending[1:2]).blocks)

    assert "Alpha" not in text and "/gallery/" not in text


def test_no_member_is_named(db_session: Session, admin: Actor, lead: Actor, lending) -> None:
    text = words(_save(db_session, admin, lending).blocks)

    assert PROFILES[lead.user.weave_sub][0] not in text
    assert lead.user.weave_sub not in text


def test_a_project_that_never_used_the_groups_compute_cant_be_named(db_session: Session, admin: Actor, lending) -> None:
    row = _save(db_session, admin, lending)

    assert "Gamma" not in words(row.blocks)
    assert len(row.project_ids) == 2


def test_a_machine_that_never_ran_the_job_isnt_use(db_session: Session, projects) -> None:
    rental(db_session, projects[0], at(5), provider="partner", machine=f"{SITE}/m-1", hours=0)

    assert not partner_reports.lent(db_session, SITE, JANUARY).used


def test_a_quiet_month_says_so(db_session: Session, admin: Actor) -> None:
    text = words(_save(db_session, admin, note="We hope to use more next month.").blocks)

    assert "No Ganymede project ran on your compute in January 2027." in text
    assert "We hope to use more next month." in text


def test_the_groups_an_admin_sees(db_session: Session, admin: Actor, lending) -> None:
    partner_reports.add_contact(db_session, admin, source=OTHER, email="a@example.org")

    assert partner_reports.sources(db_session, sites={SITE}) == ["ospool", SITE, OTHER]


# -- Months ------------------------------------------------------------------------------------------------------


def test_only_months_that_are_over_have_a_report_from_january_on() -> None:
    assert partner_reports.open_months(at(20)) == []
    assert partner_reports.open_months(SENDING) == [JANUARY]
    assert [month.key for month in partner_reports.open_months(at(2, 7))] == ["2027-06", "2027-05", "2027-04"]


def test_a_month_that_isnt_over_cant_be_written(db_session: Session, admin: Actor) -> None:
    with pytest.raises(InvalidState):
        _save(db_session, admin, month=Month.parse("2027-02"))


# -- Contacts ----------------------------------------------------------------------------------------------------


def test_contacts_are_added_once_and_the_audit_log_has_no_address(db_session: Session, admin: Actor) -> None:
    contact = partner_reports.add_contact(db_session, admin, source=SITE, email=" Lab@Example.org ")
    with pytest.raises(ValidationFailed):
        partner_reports.add_contact(db_session, admin, source=SITE, email="lab@example.org")
    partner_reports.add_contact(db_session, admin, source=OTHER, email="lab@example.org")
    partner_reports.remove_contact(db_session, admin, contact_id=contact.id)

    assert partner_reports.contacts(db_session, SITE) == []
    events = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action.like("partner_contact%"))).all()
    assert len(events) == 3
    assert not [event for event in events if "example" in str(event.payload)]


@pytest.mark.parametrize("email", ["", "lab", "lab@example", "a@b.org, c@d.org", "Lab <lab@example.org>", "a b@c.org"])
def test_a_contact_needs_one_address(db_session: Session, admin: Actor, email: str) -> None:
    with pytest.raises(ValidationFailed):
        partner_reports.add_contact(db_session, admin, source=SITE, email=email)


def test_only_an_admin_touches_partner_reports(db_session: Session, make_actor, admin: Actor, lending) -> None:
    reviewer = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    contact = _ready(db_session, admin)
    row = _save(db_session, admin)

    with pytest.raises(NotAllowed):
        partner_reports.add_contact(db_session, reviewer, source=SITE, email="x@example.org")
    with pytest.raises(NotAllowed):
        partner_reports.remove_contact(db_session, reviewer, contact_id=contact.id)
    with pytest.raises(NotAllowed):
        _save(db_session, reviewer)
    with pytest.raises(NotAllowed):
        _approve(db_session, reviewer, row)


def test_an_unknown_source_is_not_found(db_session: Session, admin: Actor) -> None:
    with pytest.raises(NotFound):
        partner_reports.add_contact(db_session, admin, source="vast", email="x@example.org")


# -- Approval ----------------------------------------------------------------------------------------------------


def test_approving_queues_what_the_admin_read(db_session: Session, admin: Actor, lending) -> None:
    contact = _ready(db_session, admin)
    row = _save(db_session, admin, lending[:1])
    read = list(row.blocks)
    lending[0].title = "Renamed since"
    db_session.flush()

    queued = _approve(db_session, admin, row)

    assert [(send.recipient, send.blocks) for send in queued] == [(str(contact.id), read)]
    assert row.state is PartnerReportState.APPROVED
    with pytest.raises(InvalidState):
        _save(db_session, admin)
    with pytest.raises(InvalidState):
        _approve(db_session, admin, row)
    assert len(db_session.scalars(sa.select(MonthlyReport)).all()) == 1


def test_a_report_that_changed_since_isnt_approved(db_session: Session, admin: Actor, lending) -> None:
    _ready(db_session, admin)
    read = _save(db_session, admin)
    read = digest(read.subject, read.blocks)
    row = _save(db_session, admin, lending[:1])

    with pytest.raises(InvalidState, match="changed since"):
        _approve(db_session, admin, row, read)


def test_approval_needs_reports_on_and_someone_to_read_it(db_session: Session, admin: Actor, lending) -> None:
    row = _save(db_session, admin)
    with pytest.raises(InvalidState, match="Turn on"):
        _approve(db_session, admin, row)
    contact = _ready(db_session, admin)
    partner_reports.remove_contact(db_session, admin, contact_id=contact.id)
    with pytest.raises(InvalidState, match="Add someone"):
        _approve(db_session, admin, row)


def test_an_admin_is_told_which_reports_wait(db_session: Session, admin: Actor, lending) -> None:
    assert partner_reports.to_approve(db_session, JANUARY) == []  # nobody to send one to
    _ready(db_session, admin)
    partner_reports.add_contact(db_session, admin, source="ospool", email="o@example.org")
    assert partner_reports.to_approve(db_session, JANUARY) == [SITE, "ospool"]

    _approve(db_session, admin, _save(db_session, admin))

    assert partner_reports.to_approve(db_session, JANUARY) == ["ospool"]


# -- Months ------------------------------------------------------------------------------------------------------


def _hours_of(session: Session, key: str) -> tuple[Decimal, int]:
    total = partner_reports.lent(session, SITE, Month.parse(key)).total
    return total.gpu_hours, total.jobs


def _ran(session: Session, project, began: datetime, *, hours: float, gpus: int = 1) -> ComputeInstance:
    job = rental(session, project, began, provider="partner", machine=f"{SITE}/m-1", hours=hours, gpus=gpus)
    return session.scalars(sa.select(ComputeInstance).where(ComputeInstance.job_id == job.id)).one()


def test_a_run_past_the_months_end_counts_in_each_month_it_ran_in(db_session: Session, admin: Actor, projects) -> None:
    began = datetime(2027, 1, 31, 20, tzinfo=UTC)
    machine = _ran(db_session, projects[0], began, hours=4, gpus=2)
    assert _hours_of(db_session, "2027-01") == (8, 1)
    assert _hours_of(db_session, "2027-02") == (0, 0)  # it ended as February began

    machine.run_seconds = 40 * 24 * 3600  # it went on to March 12, 20:00
    db_session.flush()
    assert _hours_of(db_session, "2026-12") == (0, 0)
    assert _hours_of(db_session, "2027-01") == (8, 1)  # as it was when the report went out
    assert _hours_of(db_session, "2027-02") == (28 * 24 * 2, 1)
    assert _hours_of(db_session, "2027-03") == ((11 * 24 + 20) * 2, 1)
    assert "In January 2027: 8.0 GPU-hours in 1 job" in words(
        partner_reports.write(
            db_session, SITE, Month.parse("2027-02"), project_ids=set(), note="", base_url=BASE_URL
        ).blocks
    )


def test_a_run_counts_from_when_it_ran_not_from_when_it_was_rented(db_session: Session, projects) -> None:
    machine = _ran(db_session, projects[0], datetime(2027, 1, 31, 23, tzinfo=UTC), hours=3)
    machine.running_since = datetime(2027, 2, 1, 1, tzinfo=UTC)  # the image took two hours
    db_session.flush()

    assert _hours_of(db_session, "2027-01") == (0, 0)
    assert _hours_of(db_session, "2027-02") == (3, 1)


def test_a_project_that_ran_only_after_the_month_isnt_named_as_completed_in_it(db_session: Session, projects) -> None:
    machine = _ran(db_session, projects[0], datetime(2027, 1, 31, 23, tzinfo=UTC), hours=3)
    complete(db_session, projects[0], at(31))
    assert partner_reports.lent(db_session, SITE, JANUARY).completed == (projects[0],)

    machine.running_since = datetime(2027, 2, 1, 1, tzinfo=UTC)
    db_session.flush()
    assert partner_reports.lent(db_session, SITE, JANUARY).completed == ()


def test_a_machine_counts_the_gpus_it_had(db_session: Session, projects) -> None:
    """A cluster's machine is replaced by one with more GPUs, and its job then says that number."""
    first = _ran(db_session, projects[0], at(5), hours=2, gpus=8)
    machine = PartnerMachine(
        site_code=SITE, machine_key="m-1", gpu_name="RTX 4090", num_gpus=4, first_seen_at=at(1), last_seen_at=at(5)
    )
    db_session.add(machine)
    db_session.flush()
    db_session.add(
        PartnerAssignment(
            machine_id=machine.id, label=first.label, gpu_indexes=[0, 1, 2, 3], disk_gb=10, launch={}, created_at=at(5)
        )
    )
    db_session.flush()

    assert _hours_of(db_session, "2027-01") == (8, 1)
