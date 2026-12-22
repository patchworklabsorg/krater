"""HTTP-level tests for the review queue page, /reviews."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.conftest import MEMBER_SUB, REVIEWER_SUB


def test_reviews_page_requires_sign_in(client: TestClient) -> None:
    response = client.get("/reviews", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_non_reviewer_gets_403(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    response = client.get("/reviews")

    assert response.status_code == 403


def test_reviewer_sees_their_queue(client: TestClient, login_as, submitted_project) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Needs review")

    login_as(REVIEWER_SUB)
    response = client.get("/reviews")

    assert response.status_code == 200
    assert "Needs review" in response.text
    assert f"/projects/{project.id}" in response.text


def test_the_queue_says_who_asks_what_and_how_long_it_waited(
    client: TestClient, login_as, submitted_project, db_session: Session
) -> None:
    project = submitted_project(login_as(MEMBER_SUB), summary="A rover that maps caves.")
    project.current_revision.submitted_at = datetime.now(UTC) - timedelta(days=3, hours=1)
    db_session.commit()

    login_as(REVIEWER_SUB)
    page = client.get("/reviews").text

    assert "A rover that maps caves." in page
    assert "Proposal by Mia Member" in page
    assert "waiting 3 days" in page


def test_only_reviewers_get_the_reviews_link(client: TestClient, login_as, submitted_project) -> None:
    link = '<a class="site-nav__link" href="/reviews"'
    project = submitted_project(login_as(MEMBER_SUB))
    assert link not in client.get("/").text

    login_as(REVIEWER_SUB)
    assert link in client.get("/").text
    assert link in client.get("/gallery").text  # a page that never loads the user remembers it
    assert '<a class="back-link" href="/reviews">' in client.get(f"/projects/{project.id}").text


def test_the_decision_shows_what_it_turns_on_and_folds_the_rare_choices(
    client: TestClient, login_as, submitted_project
) -> None:
    project = submitted_project(login_as(MEMBER_SUB))
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}").text
    card = page[page.index('id="decision"') : page.index('id="team"')]
    assert "Asks for" in card and "Approvals" in card
    assert "<details open" not in card.replace(' class="estimator__more"', "").replace(' class="decision__reject"', "")
    refused = client.post(
        f"/projects/{project.id}/review",
        data={
            "decision": "reject",
            "reason": "",
            "csrf_token": page.split('name="csrf_token" value="')[1].split('"')[0],
        },
    )
    assert '<details class="decision__reject" open>' in refused.text
    login_as(MEMBER_SUB)
    assert 'id="decision"' not in client.get(f"/projects/{project.id}").text
