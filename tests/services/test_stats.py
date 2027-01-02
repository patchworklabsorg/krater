"""Krater's statistics (`krater.services.stats`): periods, accelerator hours, money and counts."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from krater.models import (
    BudgetEntry,
    BudgetEntryKind,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobKind,
    ComputeJobState,
    HeldGrant,
    OspoolGrant,
    OspoolUsageDay,
    PastProject,
    Project,
    ProjectStatus,
    SpendSnapshot,
    SpendSource,
)
from krater.services import stats
from krater.services.errors import NotAllowed, ValidationFailed
from tests.factories import approved_project, submitted_project
from tests.factories import compute_job as _compute_job

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
BEGAN = date(2026, 9, 1)
DECEMBER = stats.Period(date(2026, 12, 1), date(2026, 12, 20))


def _project(session, actor, **fields) -> Project:
    project = Project(
        **{"title": "Rover", "submitter_id": actor.user.id, "status": ProjectStatus.APPROVED, "created_at": NOW}
        | fields
    )
    session.add(project)
    session.flush()
    return project


def compute_job(session, project, member, **fields):
    return _compute_job(session, project, member, **{"queued_at": NOW, **fields})


@pytest.fixture
def project(db_session, member) -> Project:
    return _project(db_session, member, created_at=datetime(2026, 9, 1, tzinfo=UTC))


def _machine(session, job, *events, at=None, **fields) -> ComputeInstance:
    """A machine of `job` with `events`, each `(kind, when)`."""
    row = ComputeInstance(
        job_id=job.id,
        **{
            "attempt": 1,
            "provider": "vast",
            "label": f"krater-{uuid.uuid4().hex}",
            "state": ComputeInstanceState.DESTROYED,
            "provider_offer_id": "1",
            "gpu_name": "RTX 4090",
            "interruptible": True,
            "gpu_microusd": 100_000,
            "disk_microusd": 0,
            "created_at": at or (events[0][1] if events else NOW),
            **fields,
        },
    )
    session.add(row)
    session.flush()
    for kind, when in events:
        session.add(ComputeEvent(job_id=job.id, instance_id=row.id, kind=kind, message=kind, at=when))
        session.flush()
    return row


def _at(day: int, hour: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=UTC)


def _read(session, admin, chosen=DECEMBER, **kwargs) -> stats.Stats:
    return stats.read(session, admin, chosen, began=BEGAN, now=NOW, **kwargs)


# -- Periods


def test_each_choice_is_whole_days_up_to_today() -> None:
    def chosen(choice: str) -> tuple[str, str, int]:
        found = stats.period(choice, began=BEGAN, now=NOW)
        return found.first.isoformat(), found.last.isoformat(), len(found.buckets())

    assert chosen("7d") == ("2026-12-14", "2026-12-20", 7)
    assert chosen("30d") == ("2026-11-21", "2026-12-20", 30)
    assert chosen("90d")[2] == 90
    assert chosen("12m") == ("2026-01-01", "2026-12-20", 12)
    assert chosen("all") == ("2026-09-01", "2026-12-20", 4)  # 111 days, so by month


def test_twelve_months_cross_the_new_year() -> None:
    found = stats.period("12m", began=BEGAN, now=datetime(2027, 3, 5, tzinfo=UTC))

    assert found.first == date(2026, 4, 1) and len(found.buckets()) == 12


def test_your_own_dates_are_cut_to_the_days_krater_has() -> None:
    found = stats.period("custom", began=BEGAN, now=NOW, first="0001-01-01", last="9999-12-31")

    assert found == stats.Period(BEGAN, NOW.date())


def test_dates_before_krater_began_are_an_empty_day_and_no_error() -> None:
    found = stats.period("custom", began=BEGAN, now=NOW, first="2020-01-01", last="2020-02-01")

    assert found == stats.Period(BEGAN, BEGAN)


@pytest.mark.parametrize(
    ("first", "last"), [("2026-12-10", "2026-12-01"), ("yesterday", ""), ("2027-01-01", "2027-02-01")]
)
def test_dates_that_make_no_period_are_refused(first, last) -> None:
    with pytest.raises(ValidationFailed):
        stats.period("custom", began=BEGAN, now=NOW, first=first, last=last)


# -- Accelerator hours


def test_a_resumed_box_keeps_the_hours_from_before_its_stop(db_session, admin, member, project) -> None:
    box = compute_job(db_session, project, member, kind=ComputeJobKind.BOX, num_gpus=2, started_at=_at(2))
    _machine(
        db_session,
        box,
        ("running", _at(2)),
        ("stopped", _at(2, 5)),
        ("resumed", _at(4)),
        destroyed_at=_at(4, 1),
        run_seconds=3600,  # since the resume alone
    )

    found = _read(db_session, admin)

    assert found.now.accelerator_hours == Decimal("12.0")  # 5 hours and 1 hour, on 2 GPUs
    assert found.now.boxes == 1 and found.now.jobs == 0


def test_a_pause_and_a_self_stop_dont_count(db_session, admin, member, project) -> None:
    job = compute_job(db_session, project, member)
    _machine(
        db_session,
        job,
        ("running", _at(2)),
        ("paused", _at(2, 1)),
        ("resumed", _at(2, 10)),
        ("self_stopped", _at(2, 12)),
        destroyed_at=_at(3),
    )

    assert _read(db_session, admin).now.accelerator_hours == Decimal("3.0")


def test_a_machine_that_runs_counts_up_to_now(db_session, admin, member, project) -> None:
    job = compute_job(db_session, project, member, state=ComputeJobState.RUNNING)
    _machine(db_session, job, ("running", NOW - timedelta(hours=4)), state=ComputeInstanceState.RUNNING)

    assert _read(db_session, admin).now.accelerator_hours == Decimal("4.0")


def test_lambda_stops_counting_at_the_terminate_call(db_session, admin, member, project) -> None:
    job = compute_job(db_session, project, member)
    _machine(
        db_session,
        job,
        ("running", _at(2)),
        provider="lambda",
        destroy_requested_at=_at(2, 2),
        destroyed_at=_at(2, 3),
    )

    assert _read(db_session, admin).now.accelerator_hours == Decimal("2.0")


def test_hours_and_cost_are_shared_out_over_the_days_a_machine_ran(db_session, admin, member, project) -> None:
    job = compute_job(db_session, project, member)
    ran = ("running", _at(29, 22, month=11))
    _machine(db_session, job, ran, destroyed_at=_at(1, 10), accrued_microusd=1_000_001)
    november = stats.Period(date(2026, 11, 1), date(2026, 11, 30))

    earlier, later = _read(db_session, admin, november), _read(db_session, admin)

    assert (earlier.now.accelerator_hours, later.now.accelerator_hours) == (Decimal("26.0"), Decimal("10.0"))
    assert earlier.providers[0].cost_microusd + later.providers[0].cost_microusd == 1_000_001
    assert sum(bucket.accelerator_hours for bucket in later.buckets) == Decimal("10.0")
    assert later.buckets[0].accelerator_hours == Decimal("10.0")


def test_partner_machines_ospool_and_cpu_jobs(db_session, admin, member, project) -> None:
    job = compute_job(db_session, project, member)
    _machine(
        db_session,
        job,
        at=_at(3),
        provider="partner",
        provider_machine_id="PTN-4821/m-1",
        gpu_name="RTX 3090",
        run_seconds=7200,
        accrued_microusd=300_000,
        destroyed_at=_at(3, 2),
    )
    cores = compute_job(db_session, project, member, num_gpus=0, cpu_cores=8, gpu_names=[])
    _machine(db_session, cores, ("running", _at(4)), provider="azure", destroyed_at=_at(4, 1))
    grant = OspoolGrant(
        project_id=project.id,
        ospool_project_name="PatchworkLabs_Ganymede01",
        counted_from=date(2026, 12, 1),
        gpu_name="A100",
        actor_id=admin.user.id,
        reason="approved",
    )
    db_session.add(grant)
    db_session.flush()
    db_session.add(
        OspoolUsageDay(
            grant_id=grant.id,
            day=date(2026, 12, 5),
            gpu_hours=Decimal("10.5"),
            core_hours=Decimal(50),
            cpu_core_hours=Decimal(20),
            jobs=3,
            value_cents=1_050,
            core_value_cents=10,
            imported_at=NOW,
        )
    )
    db_session.flush()

    found = _read(db_session, admin)

    assert found.now.accelerator_hours == Decimal("12.5")
    assert found.now.core_hours == Decimal("28.0")  # never counted as accelerator hours
    assert found.now.donated_cents == 1_060 and found.now.cash_cents == 0
    assert [(line.name, line.job_count) for line in found.providers] == [
        ("OSPool", 3),
        ("Partner compute", 1),
        ("Azure", 1),
    ]
    assert [(line.name, line.cost_cents) for line in found.sites] == [("PTN-4821", 30)]
    assert [line.name for line in found.gpus] == ["Model not reported (OSPool)", "RTX 3090"]
    assert stats.total_accelerator_hours(db_session, now=NOW) == Decimal("12.5")


def test_admins_test_runs_are_in_no_figure(db_session, admin) -> None:
    test = _project(db_session, admin, admin_test=True)
    job = compute_job(db_session, test, admin, started_at=_at(2), ended_at=_at(2, 1))
    _machine(db_session, job, ("running", _at(2)), destroyed_at=_at(3), accrued_microusd=500_000)
    _machine(db_session, job, at=_at(2), attempt=2, provider="partner", run_seconds=3600, destroyed_at=_at(3))
    _entry(db_session, admin, test, BudgetEntryKind.INITIAL_APPROVAL, 500, _at(2))
    _spent(db_session, test, 50, _at(2))

    found = _read(db_session, admin)

    assert found.now == stats.Figures()
    assert (found.providers, found.top_by_hours, found.top_by_spend) == ([], [], [])
    assert stats.total_accelerator_hours(db_session, now=NOW) == 0


# -- Money


def _entry(session, actor, project, kind, cents, at) -> None:
    session.add(
        BudgetEntry(project_id=project.id, kind=kind, amount_cents=cents, actor_id=actor.user.id, created_at=at)
    )
    session.flush()


def _spent(session, project, cents, at, cash=None) -> None:
    session.add(
        SpendSnapshot(
            project_id=project.id,
            estimated_spend_cents=cents,
            cash_spend_cents=cash,
            source=SpendSource.VAST_ESTIMATE,
            taken_at=at,
        )
    )
    session.flush()


def test_what_is_returned_doesnt_shrink_what_was_granted(db_session, admin, project) -> None:
    _entry(db_session, admin, project, BudgetEntryKind.INITIAL_APPROVAL, 10_000, _at(2))
    _entry(db_session, admin, project, BudgetEntryKind.AMENDMENT, 5_000, _at(3))
    _entry(db_session, admin, project, BudgetEntryKind.ADMIN_ADJUSTMENT, -1_000, _at(4))
    _entry(db_session, admin, project, BudgetEntryKind.RECLAIM, -6_000, _at(5))
    _entry(db_session, admin, project, BudgetEntryKind.AMENDMENT, 700, _at(30, month=10))
    db_session.add(
        HeldGrant(project_id=project.id, kind=BudgetEntryKind.AMENDMENT, amount_cents=900, actor_id=admin.user.id)
    )
    db_session.flush()

    found = _read(db_session, admin)

    assert (found.now.granted_cents, found.now.returned_cents, found.held_cents) == (14_000, 6_000, 900)
    assert found.now.average_grant_cents == 10_000


def test_spend_is_what_each_projects_total_moved_by(db_session, admin, member, project) -> None:
    other = _project(db_session, member, title="Boat")
    _spent(db_session, project, 1_000, _at(25, month=11))
    _spent(db_session, project, 1_500, _at(2), cash=1_200)
    _spent(db_session, project, 1_400, _at(3), cash=1_100)  # a correction
    _spent(db_session, other, 50, _at(3, 23))
    november = stats.Period(date(2026, 11, 1), date(2026, 11, 30))

    found = _read(db_session, admin)

    assert (found.now.cash_cents, found.now.donated_cents) == (150, 300)
    assert [(b.cash_cents, b.donated_cents) for b in found.buckets[1:3]] == [(200, 300), (-50, 0)]
    assert [(line.title, line.spend_cents) for line in found.top_by_spend] == [("Rover", 400), ("Boat", 50)]
    assert _read(db_session, admin, november).now.cash_cents == 1_000


# -- Counts


def test_jobs_projects_and_people(db_session, admin, member, project) -> None:
    for state in (ComputeJobState.SUCCEEDED, ComputeJobState.SUCCEEDED, ComputeJobState.FAILED):
        compute_job(db_session, project, member, state=state, started_at=_at(2), ended_at=_at(3))
    compute_job(db_session, project, member, state=ComputeJobState.CANCELLED, started_at=_at(2), ended_at=_at(3))
    compute_job(db_session, project, member, state=ComputeJobState.QUEUED)
    ran = compute_job(db_session, project, member, started_at=_at(1, month=11), ended_at=_at(2, month=11))
    _machine(db_session, ran, ("running", _at(2)), destroyed_at=_at(2, 1))
    _project(db_session, member, status=ProjectStatus.COMPLETED, finished_at=_at(6))
    for finished in (date(2026, 12, 1), date(2024, 5, 1), None):
        db_session.add(PastProject(title="Old", finished_on=finished, published_at=NOW, created_by_id=admin.user.id))
    db_session.add(PastProject(title="Not public", finished_on=date(2026, 12, 1), created_by_id=admin.user.id))
    db_session.flush()

    now = _read(db_session, admin).now

    assert (now.jobs, now.succeeded, now.failed, now.cancelled, now.success_percent) == (4, 2, 1, 1, 67)
    assert (now.active_projects, now.people) == (1, 1)
    assert (now.completed, now.past_completed) == (1, 1)
    everything = _read(db_session, admin, stats.Period(BEGAN, NOW.date()), all_time=True)
    assert everything.now.past_completed == 3 and everything.before is None


def test_a_proposal_is_submitted_then_approved(db_session, admin, member, reviewer, weave) -> None:
    approved_project(db_session, weave, reviewer, member)
    submitted_project(db_session, member, title="Second")
    today = datetime.now(UTC)
    chosen = stats.Period(today.date() - timedelta(days=1), today.date())

    now = stats.read(db_session, admin, chosen, began=BEGAN, now=today).now

    assert (now.submitted, now.approved, now.active_projects) == (2, 1, 2)
    assert now.decision_seconds is not None and now.decision_seconds < 3600


def test_the_days_before_are_compared_only_when_krater_has_all_of_them(db_session, admin, project) -> None:
    _entry(db_session, admin, project, BudgetEntryKind.INITIAL_APPROVAL, 300, _at(15, month=11))

    found = _read(db_session, admin)

    assert found.before is not None and found.before.granted_cents == 300 and found.now.granted_cents == 0
    assert _read(db_session, admin, stats.Period(date(2026, 10, 1), NOW.date())).before is None


def test_only_admins_may_read_them(db_session, reviewer) -> None:
    with pytest.raises(NotAllowed):
        _read(db_session, reviewer)
