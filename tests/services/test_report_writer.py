"""What the monthly reports say (`krater.services.report_writer`)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from sqlalchemy.orm import Session

from krater.models import BudgetEntry, BudgetEntryKind, ComputeJobState, FundingHold, ProjectStatus
from krater.services import report_writer
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.report_blocks import MAX_BLOCKS, MAX_TEXT, Month, Report
from tests.factories import approved_project, draft_project, submitted_project
from tests.services.conftest import PROFILES, add_to_team
from tests.services.reports_support import (
    BASE_URL,
    JANUARY,
    admins_tests,
    age,
    at,
    ospool_use,
    rental,
    spent,
    together,
    update,
    words,
)

MEMBER = frozenset({GROUP_MEMBER})
REVIEWER = frozenset({GROUP_MEMBER, GROUP_REVIEWER})
ADMIN = frozenset({GROUP_MEMBER, GROUP_ADMIN})


@pytest.fixture
def lead(make_actor) -> Actor:
    return make_actor(groups=MEMBER, display_name="Lee Lead")


@pytest.fixture
def reviewer(make_actor) -> Actor:
    return make_actor(groups=REVIEWER)


@pytest.fixture
def rover(db_session: Session, weave, lead: Actor, reviewer: Actor):
    """An approved project with a $10 budget, untouched since November."""
    return age(db_session, approved_project(db_session, weave, reviewer, lead, title="Cave rover"))


def _member(session: Session, actor: Actor, month: Month = JANUARY) -> str | None:
    report = report_writer.member_report(session, actor.user, month, base_url=BASE_URL)
    return report and words(report.blocks)


def _guardian(session: Session, actor: Actor) -> str | None:
    report = report_writer.guardian_report(session, actor.user, JANUARY)
    return report and words(report.blocks)


# -- The month ---------------------------------------------------------------------------------------------------


def test_a_month_goes_out_on_the_1st_at_ten_eastern_summer_and_winter() -> None:
    assert Month.parse("2027-01").send_at == datetime(2027, 2, 1, 15, tzinfo=UTC)
    assert Month.parse("2027-06").send_at == datetime(2027, 7, 1, 14, tzinfo=UTC)
    assert Month.parse("2027-12").send_at == datetime(2028, 1, 1, 15, tzinfo=UTC)


@pytest.mark.parametrize("text", ["", "2027", "2027-13", "2027-1", "january", "2027-01-01"])
def test_only_a_month_parses(text: str) -> None:
    assert Month.parse(text) is None


def test_a_report_stays_within_weaves_limits() -> None:
    report = Report("x" * 400)
    report.text("y" * 9_000)
    report.text("   ")
    for _ in range(500):
        report.heading("More")

    assert len(report.subject) == 150
    assert len(report.blocks[0]["text"]) == MAX_TEXT
    assert len(report.blocks) == MAX_BLOCKS
    assert report.blocks[-1]["text"] == "This report was too long to send in full."


# -- Members -----------------------------------------------------------------------------------------------------


def test_a_quiet_month_has_no_report(db_session: Session, lead: Actor, rover) -> None:
    assert _member(db_session, lead) is None
    assert _guardian(db_session, lead) is None


def test_a_members_month(db_session: Session, lead: Actor, rover) -> None:
    spent(db_session, rover, 150, at(20, 12, 2026))
    spent(db_session, rover, 400, at(20))
    spent(db_session, rover, 900, at(3, 2))
    rental(db_session, rover, at(19))
    update(db_session, rover, lead.user, "The map works.", at(14))
    update(db_session, rover, lead.user, "Too late for January.", at(1, 2))

    text = _member(db_session, lead)

    assert "Cave rover\nA small rover that maps caves." in text
    assert "Status: Approved" in text
    assert "Budget used this month: $2.50" in text
    assert "Budget used so far: $4.00 of $10.00" in text
    assert "Compute: 1 job started" in text
    assert "The map works.\nProgress update from the team, January 14" in text
    assert "Too late" not in text
    assert [line for line in text.splitlines() if line.startswith("https://")] == [f"{BASE_URL}/"]


@pytest.mark.parametrize("day", [datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 1, 31, 23, 59, tzinfo=UTC)])
def test_the_months_first_and_last_moment_count(db_session: Session, lead: Actor, rover, day: datetime) -> None:
    update(db_session, rover, lead.user, "Done.", day)

    assert _member(db_session, lead) is not None


def test_teammates_get_the_same_month(db_session: Session, lead: Actor, make_actor, rover) -> None:
    mate = make_actor(groups=MEMBER)
    add_to_team(db_session, rover, mate)
    age(db_session, rover)
    update(db_session, rover, lead.user, "The map works.", at(14))

    assert _member(db_session, mate) == _member(db_session, lead)


def test_someone_who_joined_later_reads_nothing_of_the_month_before(
    db_session: Session, lead: Actor, make_actor, rover
) -> None:
    mate = make_actor(groups=MEMBER)
    member = add_to_team(db_session, rover, mate)
    update(db_session, rover, lead.user, "The map works.", at(14))
    member.accepted_at = at(1, 2)
    db_session.flush()

    assert _member(db_session, mate) is None


def test_other_projects_are_listed_as_quiet_and_finished_ones_left_out(db_session: Session, lead: Actor, rover) -> None:
    age(db_session, draft_project(db_session, lead, title="Second idea"))
    old = age(db_session, draft_project(db_session, lead, title="Old idea"))
    old.status, old.finished_at = ProjectStatus.WITHDRAWN, at(5, 12, 2026)
    update(db_session, rover, lead.user, "The map works.", at(14))

    text = _member(db_session, lead)

    assert text.index("Cave rover") < text.index("Second idea") < text.index("This month: No activity")
    assert "Old idea" not in text


def test_a_submission_is_activity(db_session: Session, lead: Actor) -> None:
    project = submitted_project(db_session, lead, title="New idea")
    age(db_session, project, at(9))

    text = _member(db_session, lead)

    assert "Status: Waiting for review" in text
    assert "Proposal submitted for review: January 9" in text
    assert "Budget" not in text


def test_a_cluster_job_is_one_job(db_session: Session, lead: Actor, rover) -> None:
    together(db_session, *(rental(db_session, rover, at(19)) for _ in range(3)))
    rental(db_session, rover, at(20))

    assert "Compute: 2 jobs started" in _member(db_session, lead)


def test_an_admins_test_runs_make_no_report_of_theirs(db_session: Session, make_actor, rover) -> None:
    admin = make_actor(groups=ADMIN)
    rental(db_session, admins_tests(db_session, admin.user), at(9))

    assert _member(db_session, admin) is None
    assert _guardian(db_session, admin) is None


# -- Parents and guardians ---------------------------------------------------------------------------------------


def test_a_guardian_reads_the_same_with_no_link_and_no_name(db_session: Session, lead: Actor, rover) -> None:
    update(db_session, rover, lead.user, "Sam and I fixed the wheels.", at(14))

    report = report_writer.guardian_report(db_session, lead.user, JANUARY)
    text = words(report.blocks)

    assert "Cave rover" in text
    assert "Sam and I fixed the wheels." in text  # the team's own words
    assert not [block for block in report.blocks if block["type"] == "link"]
    assert PROFILES[lead.user.weave_sub][0] not in text + report.subject
    assert lead.user.weave_sub not in text + report.subject


def test_only_the_team_reads_who_gave_a_grant(db_session: Session, lead: Actor, reviewer: Actor, rover) -> None:
    ospool_use(db_session, rover, reviewer.user, {date(2027, 1, 5): (12, 40), date(2027, 2, 1): (99, 99)})

    assert "Used on OSPool: 12.0 GPU-hours and 40.0 CPU core-hours" in _member(db_session, lead)
    parents = _guardian(db_session, lead)
    assert "Used on a partner's compute: 12.0 GPU-hours and 40.0 CPU core-hours" in parents
    assert "ospool" not in parents.lower()


# -- Reviewers and admins ----------------------------------------------------------------------------------------


def _staff(session: Session, actor: Actor) -> str:
    report = report_writer.staff_report(session, actor, JANUARY, base_url=BASE_URL, now=at(1, 2))
    return words(report.blocks)


def test_a_reviewers_report(db_session: Session, lead: Actor, reviewer: Actor, rover) -> None:
    waiting = submitted_project(db_session, lead, title="Weather balloon")
    age(db_session, waiting, at(22))
    spent(db_session, rover, 300, at(20))

    text = _staff(db_session, reviewer)

    assert "Proposals submitted: 1" in text
    assert "Budget used: $3.00" in text
    assert "Weather balloon (proposal), for 10 days" in text
    assert "https://krater.test/reviews" in text
    for admins_only in ("Spending by provider", "Problems", "/admin"):
        assert admins_only not in text


def test_an_admin_also_reads_spending_and_problems(db_session: Session, make_actor, rover) -> None:
    rental(db_session, rover, at(9), cents=250)
    rental(db_session, rover, at(9), provider="partner", machine="PTN-1234/m-1", cents=80)
    rental(db_session, rover, at(9, 12, 2026), cents=99_00)

    text = _staff(db_session, make_actor(groups=ADMIN))

    assert "$2.50 (1 job)" in text
    assert "worth $0.80, not paid in cash (1 job)" in text
    assert "Jobs that failed: 0 of 2 started" in text
    assert "PTN-" not in text
    assert "https://krater.test/admin" in text
    # Not a reviewer: the queue is listed, with no link to a page they can't open.
    assert "Waiting for review" in text and "/reviews" not in text


def test_a_reviewer_never_reads_their_own_project_in_the_queue(db_session: Session, reviewer: Actor) -> None:
    age(db_session, submitted_project(db_session, reviewer, title="My own"), at(22))

    assert "My own" not in _staff(db_session, reviewer)


def test_stalled_projects(db_session: Session, weave, lead: Actor, reviewer: Actor, rover) -> None:
    busy = age(db_session, approved_project(db_session, weave, reviewer, lead, title="Busy"))
    rental(db_session, busy, at(4))
    held = age(db_session, approved_project(db_session, weave, reviewer, lead, title="On hold"))
    held.funding_hold = FundingHold.AWAITING_FUNDING
    new = age(db_session, approved_project(db_session, weave, reviewer, lead, title="New"), at(28))
    used_up = age(db_session, approved_project(db_session, weave, reviewer, lead, title="Used up"))
    spent(db_session, used_up, 1_000, at(4, 12, 2026))
    db_session.flush()

    assert new.status is ProjectStatus.APPROVED
    assert report_writer.stalled(db_session, JANUARY) == [rover]
    assert "They have budget left" in _staff(db_session, reviewer)


def test_the_staff_reports_leave_out_admins_test_projects(db_session: Session, make_actor, reviewer, rover) -> None:
    admin = make_actor(groups=ADMIN)
    admins_tests(db_session, make_actor(groups=ADMIN).user)  # idle, with budget left
    tests = admins_tests(db_session, admin.user)
    rental(db_session, tests, at(9), cents=70, state=ComputeJobState.FAILED)
    spent(db_session, tests, 70, at(9))
    entry = BudgetEntry(project_id=tests.id, kind=BudgetEntryKind.ADMIN_ADJUSTMENT, amount_cents=500, created_at=at(9))
    entry.actor_id = admin.user.id
    db_session.add(entry)
    db_session.flush()

    assert report_writer.stalled(db_session, JANUARY) == [rover]
    for actor in (admin, reviewer):
        text = _staff(db_session, actor)
        assert "Approved projects running now: 1\n" in text
        assert "Budget added, less budget taken back: $0.00" in text
        assert "Budget used: $0.00" in text
        assert "Admin test runs" not in text
    text = _staff(db_session, admin)
    assert "Jobs that failed: 0 of 0 started" in text
    # What they cost is real money, so it is with the rest of the spending, which says so.
    assert "Vast.ai: $0.70 (1 job)" in text and "admins' test runs too" in text


def test_the_admins_report_counts_a_cluster_as_one_job(db_session: Session, make_actor, rover) -> None:
    machines = [
        rental(db_session, rover, at(9), provider="partner", machine=f"PTN-1234/m-{n}", cents=50, state=state)
        for n, state in enumerate((ComputeJobState.FAILED, ComputeJobState.FAILED, ComputeJobState.RUNNING))
    ]
    together(db_session, *machines)

    text = _staff(db_session, make_actor(groups=ADMIN))

    assert "worth $1.50, not paid in cash (1 job)" in text
    assert "Jobs that failed: 1 of 1 started" in text
