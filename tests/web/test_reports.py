"""`/account/reports` and `/admin/reports`: who gets in, and what they do (`krater.services.monthly_reports` and
`partner_reports` have the rules)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import (
    MonthlyReport,
    MonthlyReportKind,
    MonthlyReportState,
    PartnerContact,
    PartnerReport,
    PartnerReportState,
    ReportSend,
)
from krater.services import site_settings
from krater.web import report_pdf
from krater.web.routers import reports as reports_router
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.services.reports_support import SENDING, age, at, complete, rental

SITE = "PTN-1234"
PAGE = f"/admin/reports/partners/{SITE}"


@pytest.fixture(autouse=True)
def _february(monkeypatch) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return SENDING.astimezone(tz)

    monkeypatch.setattr(reports_router, "datetime", Clock)


def _text(response) -> str:
    assert response.status_code == 200, response.text[:300]
    return " ".join(re.sub(r"<[^>]*>", " ", response.text).split())


def _post(client: TestClient, path: str, page: str, **data):
    token = get_csrf_token(client.get(page).text)
    return client.post(path, data={"csrf_token": token, **data}, follow_redirects=False)


def _row(session: Session, sub: str, kind: MonthlyReportKind, text: str, month: int = 1, **fields) -> None:
    fields = {"state": MonthlyReportState.SENT, "sent_at": SENDING, "subject": f"{kind.value} subject", **fields}
    blocks = [{"type": "text", "text": text}, {"type": "quote", "text": "<b>Hi</b>", "by": "The team"}]
    session.add(MonthlyReport(month=date(2027, month, 1), kind=kind, recipient=sub, blocks=blocks, **fields))
    session.commit()


# -- A member's own ----------------------------------------------------------------------------------------------


def test_a_member_reads_their_reports(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    assert "No reports yet." in _text(client.get("/account/reports"))

    _row(db_session, MEMBER_SUB, MonthlyReportKind.MEMBER, "What I did")
    _row(db_session, MEMBER_SUB, MonthlyReportKind.GUARDIAN, "What my parent reads")
    _row(db_session, OTHER_MEMBER_SUB, MonthlyReportKind.MEMBER, "Somebody else")

    response = client.get("/account/reports")
    text = _text(response)
    assert "What I did" in text and "Emailed to you" in text
    assert "For your parent or guardian" in text and "What my parent reads" in text
    assert "Somebody else" not in text
    assert "&lt;b&gt;Hi&lt;/b&gt;" in response.text


def test_an_older_month_opens_by_its_link(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _row(db_session, MEMBER_SUB, MonthlyReportKind.MEMBER, "January text")
    _row(db_session, MEMBER_SUB, MonthlyReportKind.MEMBER, "February text", month=2)

    assert "February text" in _text(client.get("/account/reports"))
    assert "January text" in _text(client.get("/account/reports?month=2027-01"))
    assert client.get("/account/reports?month=2027-03").status_code == 404
    assert client.get("/account/reports?month=nope").status_code == 404


def test_reports_need_a_sign_in(client: TestClient) -> None:
    response = client.get("/account/reports", follow_redirects=False)
    assert response.status_code in (302, 303) and "/login" in response.headers["location"]


# -- Admins ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_admins_open_the_admin_pages(client: TestClient, login_as, db_session: Session, sub: str) -> None:
    user = login_as(sub)
    contact = PartnerContact(source=SITE, email="lab@example.org", added_by_id=user.id)
    db_session.add(contact)
    db_session.commit()

    for path in ("/admin/reports", "/admin/reports/preview", PAGE, f"{PAGE}/2027-01.pdf"):
        assert client.get(path).status_code == 403
    for path in (
        "/admin/reports/settings",
        "/admin/reports/send",
        f"/admin/reports/send/{contact.id}/stop",
        f"{PAGE}/send-again",
        f"{PAGE}/contacts",
        f"{PAGE}/save",
        f"{PAGE}/approve",
        f"/admin/reports/partners/contacts/{contact.id}/delete",
    ):
        assert _post(client, path, "/account/reports").status_code == 403


def test_an_admin_turns_reports_on(client: TestClient, login_as, db_session: Session) -> None:
    login_as(ADMIN_SUB)
    assert "The reports for January 2027 are going out now." in _text(client.get("/admin/reports"))

    _post(client, "/admin/reports/settings", "/admin/reports", enabled="member_reports_enabled")
    assert "A reason is required." in _text(client.get("/admin/reports"))

    chosen = ["member_reports_enabled", "staff_reports_enabled"]
    _post(client, "/admin/reports/settings", "/admin/reports", enabled=chosen, reason="Ready.")

    settings = site_settings.current(db_session)
    on = [field for field in site_settings.REPORT_SETTINGS if getattr(settings, field)]
    assert on == chosen


def test_an_admin_sends_by_hand_and_stops_it(client: TestClient, login_as, db_session: Session) -> None:
    login_as(ADMIN_SUB)
    january = {"audience": "member", "month": "2027-01"}
    _post(client, "/admin/reports/send", "/admin/reports", **january)
    assert "A reason is required." in _text(client.get("/admin/reports"))

    _post(client, "/admin/reports/send", "/admin/reports", **january, reason="Missed it.")
    text = _text(client.get("/admin/reports"))
    assert "The reports for January 2027 start to go out within a minute." in text and "Going out" in text

    send = db_session.scalars(sa.select(ReportSend)).one()
    stop = f"/admin/reports/send/{send.id}/stop"
    _post(client, stop, "/admin/reports")
    assert "Stopped. The reports that" in _text(client.get("/admin/reports")).replace("&#39;", "'")
    _post(client, stop, "/admin/reports")
    assert "gone out already" in _text(client.get("/admin/reports"))

    for bad in ({"audience": "partner"}, {"audience": ""}, {"month": "nope"}):
        data = {**january, "reason": "x", **bad}
        assert _post(client, "/admin/reports/send", "/admin/reports", **data).status_code == 404
    assert _post(client, f"/admin/reports/send/{uuid.uuid4()}/stop", "/admin/reports").status_code == 404


def test_the_admin_page_counts_and_names_nobody(client: TestClient, login_as, db_session: Session) -> None:
    login_as(ADMIN_SUB)
    _row(db_session, MEMBER_SUB, MonthlyReportKind.MEMBER, "x")
    _row(
        db_session,
        MEMBER_SUB,
        MonthlyReportKind.GUARDIAN,
        "x",
        state=MonthlyReportState.FAILED,
        detail="blocks[2] is wrong",
    )

    text = _text(client.get("/admin/reports"))

    assert "January 2027 Members 1 0 0 0" in text
    assert "Guardian, January 2027: blocks[2] is wrong" in text
    assert MEMBER_SUB not in text


def test_an_admin_previews_their_own_report(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)

    text = _text(client.get("/admin/reports/preview"))

    assert "Project Ganymede in January 2027: admin report" in text
    assert "Spending by provider" in text


def test_a_partners_report_from_contact_to_approval(
    client: TestClient, login_as, db_session: Session, approved_project
) -> None:
    lead, reviewer = login_as(MEMBER_SUB), login_as(REVIEWER_SUB)
    project = age(db_session, approved_project(lead, reviewer, title="Cave rover", summary="Maps caves."))
    rental(db_session, project, at(5), provider="partner", machine=f"{SITE}/m-1", hours=3)
    login_as(ADMIN_SUB)
    site_settings.current(db_session).partner_reports_enabled = True
    db_session.add(PartnerContact(source=SITE, email="old@example.org", added_by_id=lead.id))
    db_session.commit()

    complete(db_session, project, at(28))
    db_session.commit()

    assert "3.0 GPU-hours, 1 project, 1 completed" in _text(client.get("/admin/reports"))
    form = client.get(PAGE).text
    assert re.search(rf'value="{project.id}" checked', form)  # its gallery post is public, so it starts ticked
    _post(client, f"{PAGE}/contacts", PAGE, email="lab@example.org")
    old = db_session.scalar(sa.select(PartnerContact).where(PartnerContact.email == "old@example.org"))
    _post(client, f"/admin/reports/partners/contacts/{old.id}/delete", PAGE)
    assert [row.email for row in db_session.scalars(sa.select(PartnerContact))] == ["lab@example.org"]

    _post(client, f"{PAGE}/save", PAGE, month="2027-01", project_id=str(project.id), note="Thanks!")
    page = client.get(PAGE)
    assert "Cave rover: Maps caves." in _text(page) and "Not approved yet" in _text(page)
    assert "Cave rover: 3.0 GPU-hours on RTX 4090, 1 job" in _text(page)
    link = re.search(r'href="[^"]*(/gallery/[^"]+)"', page.text).group(1)
    assert "Cave rover" in _text(client.get(link))

    pdf = client.get(f"{PAGE}/2027-01.pdf")
    assert pdf.headers["content-type"] == "application/pdf"
    saved = db_session.scalars(sa.select(PartnerReport)).one()
    assert pdf.content == report_pdf.to_pdf(saved.subject, saved.blocks)

    read = re.search(r'name="read" value="([0-9a-f]+)"', page.text).group(1)
    _post(client, f"{PAGE}/approve", PAGE, month="2027-01", read="0" * 64)
    assert "Read it again, then approve it." in _text(client.get(PAGE))
    _post(client, f"{PAGE}/approve", PAGE, month="2027-01", read=read)

    text = _text(client.get(PAGE))
    assert "It goes to 1 contact within a few minutes." in text
    assert "Approve and send" not in text
    assert db_session.scalars(sa.select(PartnerReport)).one().state is PartnerReportState.APPROVED
    assert db_session.scalars(sa.select(MonthlyReport)).one().state is MonthlyReportState.WAITING
    assert "Send it to them" not in text

    _post(client, f"{PAGE}/contacts", PAGE, email="late@example.org")
    assert "1 of the people above" in _text(client.get(PAGE))
    _post(client, f"{PAGE}/send-again", PAGE, month="2027-01")
    text = _text(client.get(PAGE))
    assert "It goes to 1 contact within a few minutes." in text and "Send it to them" not in text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(MonthlyReport)) == 2
    _post(client, f"{PAGE}/send-again", PAGE, month="2027-01")
    assert "Everyone listed has had this report." in _text(client.get(PAGE))


def test_unknown_partners_and_months_are_not_found(client: TestClient, login_as) -> None:
    user = login_as(ADMIN_SUB)
    assert client.get("/admin/reports/partners/PTN-0000").status_code == 404
    assert client.get("/admin/reports/partners/vast").status_code == 404
    assert user.weave_sub == ADMIN_SUB


@pytest.mark.parametrize("now", [datetime(2026, 12, 23, tzinfo=UTC), SENDING])
def test_every_page_opens_with_every_kind_off(client: TestClient, login_as, db_session, monkeypatch, now) -> None:
    monkeypatch.setattr("tests.web.test_reports.SENDING", now)
    user = login_as(ADMIN_SUB)
    db_session.add(PartnerContact(source=SITE, email="lab@example.org", added_by_id=user.id))
    db_session.commit()
    settings = site_settings.current(db_session)
    assert not any(getattr(settings, field) for field in site_settings.REPORT_SETTINGS)

    for path in ("/admin", "/admin/reports", "/admin/reports/preview", PAGE, "/account/reports"):
        assert client.get(path).status_code == 200, path


def test_before_february_there_is_nothing_to_write(client: TestClient, login_as, db_session, monkeypatch) -> None:
    monkeypatch.setattr("tests.web.test_reports.SENDING", datetime(2026, 12, 22, tzinfo=UTC))
    user = login_as(ADMIN_SUB)
    db_session.add(PartnerContact(source=SITE, email="lab@example.org", added_by_id=user.id))
    db_session.commit()

    assert "You can write it from February 1." in _text(client.get(PAGE))
    assert client.get(f"{PAGE}?month=2026-11").status_code == 404
    assert "The next ones start 2027-02-01 15:00 UTC" in _text(client.get("/admin/reports"))


# -- The PDF -----------------------------------------------------------------------------------------------------


def test_the_pdf_holds_long_text_of_any_kind_and_is_the_same_each_time() -> None:
    blocks = [
        {"type": "heading", "text": "A & <b>B</b>"},
        {"type": "text", "text": "word " * 1_200},
        {"type": "facts", "items": [{"label": "Rover 🚀", "value": "long " * 100}] * 60},
        {"type": "facts", "items": [{"label": "Hours", "value": "3.0"}]},
        {"type": "list", "items": ["one", "two"]},
        {"type": "quote", "text": "We did it.", "by": "The team"},
        {"type": "link", "text": "Open", "url": "https://krater.test"},
    ]

    pdf = report_pdf.to_pdf("Subject", blocks)

    assert pdf.startswith(b"%PDF-")
    assert len(re.findall(rb"/Type /Page\b", pdf)) > 2
    assert pdf == report_pdf.to_pdf("Subject", blocks)
    assert b"/URI (https://krater.test)" in pdf
