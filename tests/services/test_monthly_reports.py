"""When the monthly reports go out, to whom, and never twice (`krater.services.monthly_reports`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, MonthlyReport, MonthlyReportState, ReportAudience
from krater.services import monthly_reports, partner_reports, site_settings
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.services.report_blocks import digest
from krater.weave import ReportReceipt, WeaveReportRefused, WeaveUnavailableError
from tests.factories import approved_project
from tests.services.reports_support import BASE_URL, JANUARY, SENDING, age, at, update

MEMBER = frozenset({GROUP_MEMBER})
REVIEWER = frozenset({GROUP_MEMBER, GROUP_REVIEWER})
ADMIN = frozenset({GROUP_MEMBER, GROUP_ADMIN})
#: After the days in which January goes out by itself.
LATER = SENDING + timedelta(days=9)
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
    # `None` for Weave: any call to it would fail.
    for now in (SENDING, LATER):
        assert _run(db_session, None, now) == monthly_reports.Result()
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
        (datetime(2027, 2, 4, 14, 59, tzinfo=UTC), "2027-01"),
        (datetime(2027, 2, 4, 15, 0, tzinfo=UTC), None),
        (datetime(2027, 7, 1, 14, 0, tzinfo=UTC), "2027-06"),  # summer time
        (datetime(2027, 1, 1, 16, 0, tzinfo=UTC), None),  # December 2026: January is the first
    ],
)
def test_a_months_reports_go_out_from_the_1st_for_3_days(now: datetime, due: str | None) -> None:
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
    assert _run(db_session, weave, SENDING + timedelta(days=2)).sent == 1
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

    del weave.report_answers[("member", lead.user.weave_sub)]
    result = _run(db_session, weave, LATER)

    assert (row.state, row.detail) == (MonthlyReportState.FAILED, "It didn't go out in time")
    assert (result.sent, result.problems) == (0, ["1 report didn't go out in time"])


def test_a_kind_turned_on_after_the_3_days_waits_for_the_next_1st(
    db_session: Session, weave, admin: Actor, rover
) -> None:
    _turn_on(db_session, admin)
    assert _run(db_session, weave, LATER) == monthly_reports.Result()
    assert _run(db_session, weave, datetime(2027, 3, 1, 15, tzinfo=UTC)).sent > 0
    assert {report.reference[:7] for report in weave.reports} == {"2027-02"}


def test_turning_a_kind_on_again_later_sends_nothing_left_over(
    db_session: Session, weave, admin: Actor, lead: Actor, rover
) -> None:
    _turn_on(db_session, admin, {"member_reports_enabled"})
    weave.report_answers[("member", lead.user.weave_sub)] = WeaveUnavailableError("down")
    _run(db_session, weave)
    weave.report_answers.clear()
    weave.reports.clear()
    _turn_on(db_session, admin, set())
    _turn_on(db_session, admin, {"member_reports_enabled"})

    assert _run(db_session, weave, LATER).sent == 0
    assert weave.reports == []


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


# -- By hand -----------------------------------------------------------------------------------------------------


def _by_hand(session: Session, admin: Actor, audience: str = "member", month=JANUARY, now=LATER, reason="Late start."):
    return monthly_reports.send_by_hand(
        session, admin, audience=ReportAudience(audience), month=month, reason=reason, now=now
    )


@pytest.mark.parametrize(
    ("audience", "kinds"), [("member", {"member"}), ("guardian", {"guardian"}), ("staff", {"reviewer", "admin"})]
)
def test_an_admin_sends_a_month_by_hand_with_every_kind_off(
    db_session: Session, weave, admin: Actor, lead: Actor, rover, audience: str, kinds: set[str]
) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    send = _by_hand(db_session, admin, audience)

    _run(db_session, weave, LATER)

    assert {kind for kind, _ in _asked(weave)} == kinds
    assert {report.reference[:7] for report in weave.reports} == {"2027-01"}
    assert (send.finished_at, send.stopped) == (LATER, False)
    assert _run(db_session, weave, LATER + timedelta(minutes=1)) == monthly_reports.Result()
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == monthly_reports.AUDIT_SEND)).one()
    assert (event.payload, event.reason) == ({"month": "2027-01", "audience": audience}, "Late start.")


def test_sending_by_hand_sends_nobody_the_same_report_twice(
    db_session: Session, weave, admin: Actor, reviewer: Actor, rover
) -> None:
    _turn_on(db_session, admin)
    weave.report_answers[("reviewer", reviewer.user.weave_sub)] = WeaveReportRefused("blocks[2] is wrong")
    _run(db_session, weave)
    weave.reports.clear()
    weave.report_answers.clear()

    _by_hand(db_session, admin, "member")
    _by_hand(db_session, admin, "staff")
    _run(db_session, weave, LATER)

    # Only the one that failed goes again.
    assert _asked(weave) == [("reviewer", reviewer.user.weave_sub)]
    assert _states(db_session)["reviewer"] is MonthlyReportState.SENT


def test_a_parent_who_asked_since_gets_theirs_by_hand(
    db_session: Session, weave, admin: Actor, lead: Actor, rover
) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    _turn_on(db_session, admin, {"guardian_reports_enabled"})
    _run(db_session, weave)

    _by_hand(db_session, admin, "guardian")
    _run(db_session, weave, LATER)

    # Weave sends one email per parent and reference, so asking again reaches only the new one.
    first, second = weave.reports
    assert (first.reference, first.blocks) == (second.reference, second.blocks)
    assert _states(db_session) == {"guardian": MonthlyReportState.SENT}


def test_a_send_by_hand_goes_on_over_several_runs(
    db_session: Session, weave, admin: Actor, reviewer: Actor, make_actor, rover, monkeypatch
) -> None:
    for name in ("Two", "Three"):
        other = make_actor(groups=MEMBER)
        project = age(db_session, approved_project(db_session, weave, reviewer, other, title=name))
        update(db_session, project, other.user, "Done.", at(3))
    monkeypatch.setattr(monthly_reports, "WRITTEN_PER_RUN", 1)
    send = _by_hand(db_session, admin)

    assert [_run(db_session, weave, LATER).sent for _ in range(3)] == [1, 1, 1]
    assert send.finished_at is None
    assert _run(db_session, weave, LATER).sent == 0
    assert send.finished_at is not None


def test_stopping_holds_back_what_hasnt_gone(
    db_session: Session, weave, admin: Actor, lead: Actor, reviewer: Actor, make_actor, rover, monkeypatch
) -> None:
    other = make_actor(groups=MEMBER)
    project = age(db_session, approved_project(db_session, weave, reviewer, other, title="Two"))
    update(db_session, project, other.user, "Done.", at(3))
    monkeypatch.setattr(monthly_reports, "SENT_PER_RUN", 1)
    send = _by_hand(db_session, admin)
    _run(db_session, weave, LATER)

    monthly_reports.stop(db_session, admin, send_id=send.id, now=LATER)
    _run(db_session, weave, LATER)

    assert len(weave.reports) == 1 and send.stopped
    assert [row.state for row in db_session.scalars(sa.select(MonthlyReport))] == [MonthlyReportState.SENT]
    with pytest.raises(InvalidState):
        monthly_reports.stop(db_session, admin, send_id=send.id, now=LATER)

    # Sending again reaches the one left out.
    _by_hand(db_session, admin)
    _run(db_session, weave, LATER)
    assert len({report.sub for report in weave.reports}) == len(weave.reports) == 2


def test_stopping_keeps_a_guardians_report_weave_took_before(
    db_session: Session, weave, admin: Actor, lead: Actor, rover
) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    _turn_on(db_session, admin, {"guardian_reports_enabled"})
    _run(db_session, weave)

    send = _by_hand(db_session, admin, "guardian")
    monthly_reports.stop(db_session, admin, send_id=send.id, now=LATER)

    assert _states(db_session) == {"guardian": MonthlyReportState.SENT}
    assert len(monthly_reports.for_member(db_session, lead.user)) == 1


def test_a_send_stopped_while_the_worker_writes_adds_nothing(
    db_session: Session, weave, admin: Actor, lead: Actor, rover, monkeypatch
) -> None:
    weave.set_minor(lead.user.weave_sub, True)
    send = _by_hand(db_session, admin, "guardian")
    get_user = weave.get_user

    def stopped_meanwhile(sub):
        monthly_reports.stop(db_session, admin, send_id=send.id, now=LATER)
        return get_user(sub)

    monkeypatch.setattr(weave, "get_user", stopped_meanwhile)
    _run(db_session, weave, LATER)

    assert weave.reports == []
    assert db_session.scalars(sa.select(MonthlyReport)).all() == []
    assert send.stopped


def test_a_send_by_hand_waits_out_an_outage_for_14_days(
    db_session: Session, weave, admin: Actor, lead: Actor, rover
) -> None:
    send = _by_hand(db_session, admin)
    weave.report_answers[("member", lead.user.weave_sub)] = WeaveUnavailableError("down")
    _run(db_session, weave, LATER)
    _run(db_session, weave, LATER + timedelta(days=13))
    assert send.finished_at is None and _states(db_session) == {"member": MonthlyReportState.WAITING}

    _run(db_session, weave, LATER + timedelta(days=15))
    assert send.finished_at is not None and _states(db_session) == {"member": MonthlyReportState.FAILED}


def test_what_cant_be_sent_by_hand(db_session: Session, admin: Actor, reviewer: Actor) -> None:
    with pytest.raises(NotAllowed):
        _by_hand(db_session, reviewer)
    with pytest.raises(ValidationFailed):
        _by_hand(db_session, admin, reason=" ")
    for month, now in (
        (JANUARY.previous, LATER),  # before the first month
        (JANUARY.next, LATER),  # not over
        (JANUARY, datetime(2027, 2, 1, 14, 59, tzinfo=UTC)),  # not due yet
        (JANUARY, datetime(2027, 6, 2, tzinfo=UTC)),  # too long ago
    ):
        with pytest.raises(InvalidState):
            _by_hand(db_session, admin, month=month, now=now)

    _by_hand(db_session, admin)
    with pytest.raises(InvalidState, match="going out already"):
        _by_hand(db_session, admin)

    # On, and in its 3 days: it goes by itself.
    _turn_on(db_session, admin, {"staff_reports_enabled"})
    with pytest.raises(InvalidState, match="going out already"):
        _by_hand(db_session, admin, "staff", now=SENDING)

    send = monthly_reports.recent_sends(db_session)[0]
    with pytest.raises(NotAllowed):
        monthly_reports.stop(db_session, reviewer, send_id=send.id, now=LATER)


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


def test_a_contact_added_after_approval_gets_the_same_report(
    db_session: Session, weave, admin: Actor, approved
) -> None:
    contact, row = approved
    partner_reports.approve(
        db_session, admin, source=row.source, month=JANUARY, read=digest(row.subject, row.blocks), now=SENDING
    )
    weave.report_answers[("partner", "lab@example.org")] = WeaveReportRefused("no")
    _run(db_session, weave)
    weave.report_answers.clear()
    weave.reports.clear()
    added = partner_reports.add_contact(db_session, admin, source=row.source, email="new@example.org")
    assert {to.id for to in partner_reports.without_it(db_session, row)} == {contact.id, added.id}

    partner_reports.send_again(db_session, admin, source=row.source, month=JANUARY, now=LATER)
    _run(db_session, weave, LATER)

    assert sorted(report.to for report in weave.reports) == ["lab@example.org", "new@example.org"]
    assert {report.subject for report in weave.reports} == {row.subject}
    with pytest.raises(InvalidState, match="Everyone"):
        partner_reports.send_again(db_session, admin, source=row.source, month=JANUARY, now=LATER)


def test_only_an_approved_report_is_sent_again(db_session: Session, admin: Actor, reviewer: Actor, approved) -> None:
    _contact, row = approved
    with pytest.raises(NotAllowed):
        partner_reports.send_again(db_session, reviewer, source=row.source, month=JANUARY, now=LATER)
    with pytest.raises(InvalidState, match="Approve"):
        partner_reports.send_again(db_session, admin, source=row.source, month=JANUARY, now=LATER)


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
