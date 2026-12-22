"""`/admin/drafts`: who gets in, and what it shows (`krater.services.drafts` has the rules)."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import DraftReminder
from krater.services import drafts, site_settings
from krater.stash.access import NEEDS_ACCESS, Access
from krater.web.routers import projects as projects_router
from krater.web.routers.projects import get_stash_access
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.test_projects_slack_membership import GUEST_SUB

REPO = "https://github.com/someone/rover"


def _text(client: TestClient) -> str:
    response = client.get("/admin/drafts")
    assert response.status_code == 200
    return " ".join(re.sub(r"</?time[^>]*>", "", response.text).split())  # each `<time>` as its words


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_members_and_reviewers_are_kept_out(client: TestClient, login_as, create_project, sub: str) -> None:
    create_project(login_as(MEMBER_SUB))
    login_as(sub)

    assert client.get("/admin/drafts").status_code == 403


def test_signed_out_goes_to_sign_in(client: TestClient) -> None:
    response = client.get("/admin/drafts", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_an_admin_sees_each_draft_with_its_blockers(
    client: TestClient, login_as, create_project, submitted_project, weave_stub, db_session: Session
) -> None:
    weave_stub.set_demographics_answered(GUEST_SUB, False)
    blocked = create_project(login_as(GUEST_SUB), title="Cave rover", summary="", repo_url=REPO)
    sent = submitted_project(login_as(MEMBER_SUB), title="Sent already")
    db_session.commit()
    login_as(ADMIN_SUB)

    page = _text(client)

    assert f'href="/projects/{blocked.id}"' in page
    assert f'href="/projects/{sent.id}"' not in page
    assert "Gus Guest" in page
    assert "1 answer missing or too long" in page
    assert "not a full Slack member, demographics not answered" in page
    assert "Repository not checked" in page
    assert "Blocked" in page
    assert 'href="/admin/drafts"' in client.get("/admin").text


def test_no_drafts(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)

    assert "No drafts are waiting." in _text(client)


def test_the_teams_own_repository_check_shows_there(
    client: TestClient, login_as, create_project, db_session: Session
) -> None:
    class Stash:
        def result(self, url: str) -> Access:
            return Access(NEEDS_ACCESS, "pwlbot")

    projects_router._CHECKLIST_ACCESS.clear()
    client.app.dependency_overrides[get_stash_access] = Stash
    project = create_project(login_as(MEMBER_SUB), repo_url=REPO)
    db_session.commit()
    edited_at = project.current_revision.edited_at

    client.get(f"/projects/{project.id}/submit-checks/repository")
    projects_router._CHECKLIST_ACCESS.clear()
    login_as(ADMIN_SUB)

    assert "Repository not readable on" in _text(client)
    db_session.refresh(project.current_revision)
    assert project.current_revision.edited_at == edited_at  # looking isn't editing


def test_the_list_has_pages(client: TestClient, login_as, create_project, monkeypatch) -> None:
    monkeypatch.setattr(drafts, "PAGE_SIZE", 1)
    member = login_as(MEMBER_SUB)
    create_project(member, title="First one")
    create_project(member, title="Second one")
    login_as(ADMIN_SUB)

    page = " ".join(client.get("/admin/drafts?page=2").text.split())

    assert "Second one" in page
    assert "First one" not in page
    assert "Page 2 of 2, 2 drafts" in page
    assert 'href="/admin/drafts?page=1"' in page
    assert "page=3" not in page


# -- The weekly reminders' settings ----------------------------------------------------------------------------------


def _save(client: TestClient, page: str, **changes):
    data = {"csrf_token": get_csrf_token(page), "enabled": "yes", "idle_days": "7", "maximum": "3", "reason": "Go."}
    return client.post("/admin/drafts/reminders", data={**data, **changes}, follow_redirects=False)


def test_an_admin_reads_the_text_then_turns_the_reminders_on(client: TestClient, login_as, db_session: Session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/drafts").text
    assert "Off</span>" in page
    assert "is saved in Krater as a draft." in page

    response = _save(client, page, idle_days="10")

    assert response.headers["location"] == "/admin/drafts#reminders"
    settings = site_settings.current(db_session)
    assert (settings.draft_reminders_enabled, settings.draft_reminder_idle_days) == (True, 10)
    assert "Reminder settings saved." in client.get("/admin/drafts").text


def test_an_unticked_box_turns_them_off(client: TestClient, login_as, db_session: Session) -> None:
    site_settings.current(db_session).draft_reminders_enabled = True
    db_session.commit()
    login_as(ADMIN_SUB)

    _save(client, client.get("/admin/drafts").text, enabled="")

    assert site_settings.current(db_session).draft_reminders_enabled is False


def test_settings_need_a_reason(client: TestClient, login_as, db_session: Session) -> None:
    login_as(ADMIN_SUB)

    _save(client, client.get("/admin/drafts").text, reason="")

    assert "A reason is required." in client.get("/admin/drafts").text
    assert site_settings.current(db_session).draft_reminders_enabled is False


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_an_admin_changes_the_settings(client: TestClient, login_as, db_session: Session, sub: str) -> None:
    login_as(sub)

    assert _save(client, client.get("/projects/new").text).status_code == 403
    assert site_settings.current(db_session).draft_reminders_enabled is False


def test_the_list_shows_the_reminders_so_far(client: TestClient, login_as, create_project, db_session: Session) -> None:
    project = create_project(login_as(MEMBER_SUB))
    for number, delivered in ((1, 1), (2, 0)):
        db_session.add(
            DraftReminder(
                project_id=project.id,
                revision_id=project.current_revision_id,
                number=number,
                delivered=delivered,
                created_at=datetime(2026, 12, number, tzinfo=UTC),
            )
        )
    db_session.commit()
    login_as(ADMIN_SUB)

    assert "2, last 2026-12-02" in _text(client)
