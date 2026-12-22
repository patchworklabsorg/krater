"""When the monthly reports go out, to whom, and never twice (`krater.services.monthly_reports`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, MonthlyReport, MonthlyReportState
from krater.services import monthly_reports, partner_reports, site_settings
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import NotAllowed, ValidationFailed
from krater.services.report_blocks import digest
from krater.weave import ReportReceipt, WeaveReportRefused, WeaveUnavailableError
from tests.factories import approved_project
from tests.services.reports_support import BASE_URL, JANUARY, SENDING, age, at, update

MEMBER = frozenset({GROUP_MEMBER})
REVIEWER = frozenset({GROUP_MEMBER, GROUP_REVIEWER})
ADMIN = frozenset({GROUP_MEMBER, GROUP_ADMIN})
EVERY = set(site_settings.REPORT_SETTINGS)


@pytest.fixture
def lead(make_actor) -> Actor:
    return make_actor(groups=MEMBER)


@pytest.fixture
def admin(make_actor) -> Actor:
    return make_actor(groups=ADMIN | REVIEWER)


@pytest.fixture
def reviewer(make_actor) -> Actor:
    return make_actor(groups=REVIEWER)


@pytest.fixture
def rover(db_session: Session, weave, lead: Actor, reviewer: Actor):
    """A project whose lead posted an update in January."""
    project = age(db_session, approved_project(db_session, weave, reviewer, lead, title="Cave rover"))
    update(db_session, project, lead.user, "The map works.", at(14))
    return project


def _turn_on(session: Session, admin: Actor, enabled=EVERY) -> None:
    site_settings.set_monthly_reports(session, admin, enabled=set(enabled), reason="Go.")


def _run(session: Session, weave, now: datetime = SENDING) -> monthly_reports.Result:
    return monthly_reports.run(session, weave, base_url=BASE_URL, make_pdf=lambda *_: b"%PDF-1", now=now)


def _asked(weave) -> list[tuple[str, str]]:
    return sorted((report.kind, report.sub or report.to) for report in weave.reports)


def _states(session: Session) -> dict[str, MonthlyReportState]:
    return {row.kind.value: row.state for row in session.scalars(sa.select(MonthlyReport))}


# -- Settings ----------------------------------------------------------------------------------------------------


def test_everything_is_off_until_an_admin_turns_it_on(db_session: Session, weave, admin: Actor, rover) -> None:
    assert _run(db_session, weave) == monthly_reports.Result()
    assert weave.reports == []
    assert db_session.scalars(sa.select(MonthlyReport)).all() == []

    _turn_on(db_session, admin)

    event = db_session.scalars(sa.select(AuditEvent).order_by(AuditEvent.created_at.desc())).first()
    assert set(event.payload["changed"]) == EVERY


def test_the_settings_take_an_admin_and_a_reason(db_session: Session, admin: Actor, reviewer: Actor) -> None:
    with pytest.raises(NotAllowed):
        site_settings.set_monthly_reports(db_session, reviewer, enabled=EVERY, reason="Go.")
    with pytest.raises(ValidationFailed):
        site_settings.set_monthly_reports(db_session, admin, enabled=EVERY, reason=" ")


@pytest.mark.parametrize(
    ("setting", "kinds"),
    [
        ("member_reports_enabled", {"member"}),
        ("guardian_reports_enabled", {"guardian"}),
        ("staff_reports_enabled", {"reviewer", "admin"}),
        ("partner_reports_enabled", set()),
    ],
)
def test_each_kind_has_its_own_switch(
    db_session: Session, weave, admin: Actor, lead: Actor, rover, setting: str, kinds: set[str]
) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    _turn_on(db_session, admin, {setting})

    _run(db_session, weave)

    assert {kind for kind, _ in _asked(weave)} == kinds


# -- When --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "due"),
    [
        (datetime(2027, 2, 1, 14, 59, tzinfo=UTC), None),
        (datetime(2027, 2, 1, 15, 0, tzinfo=UTC), "2027-01"),
        (datetime(2027, 2, 8, 14, 59, tzinfo=UTC), "2027-01"),
        (datetime(2027, 2, 8, 15, 0, tzinfo=UTC), None),
        (datetime(2027, 7, 1, 14, 0, tzinfo=UTC), "2027-06"),  # summer time
        (datetime(2027, 1, 1, 16, 0, tzinfo=UTC), None),  # December 2026: January is the first
    ],
)
def test_a_months_reports_go_out_from_the_1st_for_a_week(now: datetime, due: str | None) -> None:
    month = monthly_reports.due_month(now)
    assert (month and month.key) == due


def test_the_admin_page_knows_when_the_next_ones_go() -> None:
    first = datetime(2027, 2, 1, 15, tzinfo=UTC)
    assert monthly_reports.next_send(datetime(2026, 12, 22, tzinfo=UTC)) == first
    assert monthly_reports.next_send(first - timedelta(minutes=1)) == first
    assert monthly_reports.next_send(first) == datetime(2027, 3, 1, 15, tzinfo=UTC)


# -- To whom -----------------------------------------------------------------------------------------------------


def test_who_gets_which_report(
    db_session: Session, weave, admin: Actor, lead: Actor, reviewer: Actor, make_actor, rover
) -> None:
    idle = make_actor(groups=MEMBER)
    _turn_on(db_session, admin)

    _run(db_session, weave)

    # One each: the admin is a reviewer too, and gets the admin's. The member with no project gets nothing.
    assert _asked(weave) == sorted(
        [
            ("member", lead.user.weave_sub),
            ("reviewer", reviewer.user.weave_sub),
            ("admin", admin.user.weave_sub),
        ]
    )
    assert idle.user.weave_sub not in str(_asked(weave))


@pytest.mark.parametrize(("minor", "asked"), [(True, True), (False, False), (None, False)])
def test_guardians_are_asked_for_only_about_a_member_under_18(
    db_session: Session, weave, admin: Actor, lead: Actor, rover, minor: bool | None, asked: bool
) -> None:
    weave.set_minor(lead.user.weave_sub, minor)
    _turn_on(db_session, admin, {"guardian_reports_enabled"})

    _run(db_session, weave)

    assert _asked(weave) == ([("guardian", lead.user.weave_sub)] if asked else [])


def test_a_locked_account_has_no_guardian_report(db_session: Session, weave, admin: Actor, lead: Actor, rover) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    weave.set_active(lead.user.weave_sub, False)
    _turn_on(db_session, admin, {"guardian_reports_enabled"})

    _run(db_session, weave)

    assert weave.reports == []


# -- Never twice, never lost ---------------------------------------------------------------------------------------


def test_nobody_gets_a_report_twice(db_session: Session, weave, admin: Actor, rover) -> None:
    _turn_on(db_session, admin)
    _run(db_session, weave)
    first = _asked(weave)

    for minutes in (1, 2, 600):
        _run(db_session, weave, SENDING + timedelta(minutes=minutes))

    assert _asked(weave) == first


def test_an_outage_waits_and_sends_the_same_report_later(
    db_session: Session, weave, admin: Actor, lead: Actor, rover
) -> None:
    _turn_on(db_session, admin, {"member_reports_enabled"})
    key = ("member", lead.user.weave_sub)
    weave.report_answers[key] = WeaveUnavailableError("could not reach Weave")

    result = _run(db_session, weave)

    assert result.sent == 0 and "could not reach Weave" in result.problems[0]
    assert _states(db_session) == {"member": MonthlyReportState.WAITING}

    del weave.report_answers[key]
    # Even once the week is over: it was written in time.
    assert _run(db_session, weave, SENDING + timedelta(days=9)).sent == 1
    first, second = weave.reports
    assert (first.reference, first.blocks) == (second.reference, second.blocks)
    assert first.reference == f"2027-01/member/{lead.user.weave_sub}"


def test_weave_down_while_reading_roles_writes_nothing_and_tries_again(
    db_session: Session, weave, admin: Actor, rover, monkeypatch
) -> None:
    _turn_on(db_session, admin, {"staff_reports_enabled"})
    db_session.commit()

    def down(role):
        raise WeaveUnavailableError("timed out")

    with monkeypatch.context() as patch:
        patch.setattr(weave, "list_users_with_role", down)
        assert "timed out" in _run(db_session, weave).problems[0]
    assert db_session.scalars(sa.select(MonthlyReport)).all() == []

    assert _run(db_session, weave).sent == 2


def test_a_refused_report_fails_alone(
    db_session: Session, weave, admin: Actor, lead: Actor, reviewer: Actor, rover
) -> None:
    _turn_on(db_session, admin)
    weave.report_answers[("reviewer", reviewer.user.weave_sub)] = WeaveReportRefused("blocks[2] is wrong")

    result = _run(db_session, weave)

    assert result.sent == 2
    assert _states(db_session)["reviewer"] is MonthlyReportState.FAILED
    assert [row.detail for row in monthly_reports.failures(db_session)] == ["blocks[2] is wrong"]
    assert reviewer.user.weave_sub not in str(result.problems)


def test_weaves_reasons_are_kept_and_not_asked_again(
    db_session: Session, weave, admin: Actor, lead: Actor, rover
) -> None:
    _turn_on(db_session, admin, {"member_reports_enabled"})
    weave.report_answers[("member", lead.user.weave_sub)] = ReportReceipt(skipped="opted_out")

    _run(db_session, weave)
    _run(db_session, weave)

    row = db_session.scalars(sa.select(MonthlyReport)).one()
    assert (row.state, row.detail) == (MonthlyReportState.SKIPPED, "Unsubscribed")
    assert len(weave.reports) == 1


@pytest.mark.parametrize("answer", [ReportReceipt(), ReportReceipt(skipped="no_recipients"), ReportReceipt(queued=2)])
def test_a_guardians_report_never_shows_whether_one_asked(
    db_session: Session, weave, admin: Actor, lead: Actor, rover, answer: ReportReceipt
) -> None:
    _turn_on(db_session, admin, {"guardian_reports_enabled"})
    weave.set_minor(lead.user.weave_sub, True)
    weave.report_answers[("guardian", lead.user.weave_sub)] = answer

    _run(db_session, weave)

    row = db_session.scalars(sa.select(MonthlyReport).where(MonthlyReport.recipient == lead.user.weave_sub)).one()
    assert (row.state, row.detail) == (MonthlyReportState.SENT, "")


def test_a_report_weave_never_takes_is_given_up(db_session: Session, weave, admin: Actor, lead: Actor, rover) -> None:
    _turn_on(db_session, admin, {"member_reports_enabled"})
    weave.report_answers[("member", lead.user.weave_sub)] = WeaveUnavailableError("down")
    _run(db_session, weave)
    row = db_session.scalars(sa.select(MonthlyReport)).one()

    _run(db_session, weave, SENDING + timedelta(days=15))

    assert row.state is MonthlyReportState.FAILED


def test_a_run_is_a_small_batch_and_the_next_one_goes_on(
    db_session: Session, weave, admin: Actor, lead: Actor, reviewer: Actor, make_actor, rover, monkeypatch
) -> None:
    for name in ("Two", "Three"):
        other = make_actor(groups=MEMBER)
        project = age(db_session, approved_project(db_session, weave, reviewer, other, title=name))
        update(db_session, project, other.user, "Done.", at(3))
    monkeypatch.setattr(monthly_reports, "SENT_PER_RUN", 2)
    _turn_on(db_session, admin, {"member_reports_enabled"})

    assert [_run(db_session, weave).sent for _ in range(3)] == [2, 1, 0]


# -- Partners ----------------------------------------------------------------------------------------------------


@pytest.fixture
def approved(db_session: Session, admin: Actor):
    """A site's approved report with one contact."""
    _turn_on(db_session, admin, {"partner_reports_enabled"})
    contact = partner_reports.add_contact(db_session, admin, source="PTN-1234", email="lab@example.org")
    row = partner_reports.save(
        db_session, admin, source="PTN-1234", month=JANUARY, project_ids=set(), note="", base_url=BASE_URL, now=SENDING
    )
    return contact, row


def test_a_partner_gets_nothing_before_an_admin_approves(db_session: Session, weave, admin: Actor, approved) -> None:
    _contact, row = approved
    _run(db_session, weave)
    assert weave.reports == []

    # Late in the month is fine: the approval decides when.
    late = SENDING + timedelta(days=20)
    partner_reports.approve(
        db_session, admin, source=row.source, month=JANUARY, read=digest(row.subject, row.blocks), now=late
    )
    assert _run(db_session, weave, late).sent == 1

    (email,) = weave.reports
    assert (email.kind, email.to, email.sub) == ("partner", "lab@example.org", None)
    assert (email.pdf_name, email.pdf) == ("ganymede-compute-2027-01.pdf", b"%PDF-1")
    assert "lab@example.org" not in repr(email) + email.reference


def test_a_contact_removed_before_it_went_gets_nothing(db_session: Session, weave, admin: Actor, approved) -> None:
    contact, row = approved
    partner_reports.approve(
        db_session, admin, source=row.source, month=JANUARY, read=digest(row.subject, row.blocks), now=SENDING
    )
    partner_reports.remove_contact(db_session, admin, contact_id=contact.id)

    _run(db_session, weave)

    assert weave.reports == []
    assert _states(db_session) == {"partner": MonthlyReportState.SKIPPED}


# -- Reading -----------------------------------------------------------------------------------------------------


def test_a_member_reads_their_own_and_the_guardians(
    db_session: Session, weave, admin: Actor, lead: Actor, reviewer: Actor, rover
) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    _turn_on(db_session, admin)
    _run(db_session, weave)

    assert sorted(row.kind.value for row in monthly_reports.for_member(db_session, lead.user)) == ["guardian", "member"]
    assert monthly_reports.for_member(db_session, reviewer.user) == []
    ((month, kinds),) = [(entry.month, dict(entry.kinds)) for entry in monthly_reports.counts(db_session)]
    assert month == JANUARY
    assert {kind.value: states for kind, states in kinds.items()} == {
        kind: {MonthlyReportState.SENT: 1} for kind in ("member", "guardian", "reviewer", "admin")
    }
