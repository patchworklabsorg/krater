"""The archive links on the project page: reviewers and admins see Stash's copy of each submitted link, the
team doesn't, and a link appears only once Stash has answered."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import StashArchiveState
from krater.services import stash_archives, stash_follows
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB

REPO = "https://github.com/someone/rover"
PAGE = "https://stash.test/archives/4k8xJm2pN9qW"


def _archived(db_session: Session, project) -> None:
    [row] = stash_archives.for_project(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_id = "arc_4k8xJm2pN9qW"
    row.page_url = PAGE
    row.archive_status = "done"
    db_session.flush()


def test_a_reviewer_sees_the_archive_link_and_its_status(
    client: TestClient, db_session: Session, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover", repo_url=REPO)
    _archived(db_session, project)

    login_as(REVIEWER_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Archived copies" in response.text
    assert f'<a href="{PAGE}">{REPO}</a>' in response.text
    assert "Archived</span>" in response.text


def test_an_admin_sees_a_pending_archive_without_a_link(
    client: TestClient, db_session: Session, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover", repo_url=REPO)

    login_as(ADMIN_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Archive pending" in response.text
    assert "stash.test" not in response.text


def test_the_team_does_not_see_the_archives(
    client: TestClient, db_session: Session, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover", repo_url=REPO)
    _archived(db_session, project)

    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Archived copies" not in response.text
    assert PAGE not in response.text


def _failed_with(db_session: Session, project, code: str, hint: str, status: str = "partial") -> None:
    _archived(db_session, project)
    [row] = stash_archives.for_project(db_session, project)
    row.archive_status = status
    row.problem_code = code
    row.problem_hint = hint
    row.problem_message = f"{code}: the detail for whoever debugs"
    db_session.flush()


PRIVATE_HINT = "The source is private. Ask the owner to share it with anyone with the link, then run the archive again."


def test_the_team_is_told_about_a_private_link_and_nothing_else(
    client: TestClient, db_session: Session, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover", repo_url=REPO)
    _failed_with(db_session, project, "not_public", PRIVATE_HINT)

    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "A link you submitted cannot be archived" in response.text
    assert "Link is private" in response.text
    # Krater's own sentence for the team, not Stash's hint, which speaks to a Stash user.
    assert "This link needs a sign-in or a share" in response.text
    assert PRIVATE_HINT not in response.text
    assert REPO in response.text
    # Pending review: an amendment is not possible yet, so the notice does not ask for one.
    assert "amendment" not in response.text.split("cannot be archived")[1][:600]
    # Not the reviewers' section, not Stash's page, not the debugging detail.
    assert "Archived copies" not in response.text
    assert PAGE not in response.text
    assert "whoever debugs" not in response.text


def test_the_team_is_not_told_about_a_problem_only_stash_can_fix(
    client: TestClient, db_session: Session, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover", repo_url=REPO)
    _failed_with(db_session, project, "blocked", "The site refused the archiver. Run the archive again later.")

    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "cannot be archived" not in response.text


def test_a_reviewer_sees_why_an_archive_failed(
    client: TestClient, db_session: Session, login_as, submitted_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover", repo_url=REPO)
    _failed_with(
        db_session,
        project,
        "not_found",
        "Nothing is at that URL. Ask for the right link, then run the archive again.",
        status="failed",
    )

    login_as(REVIEWER_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Link is dead</span>" in response.text
    assert "Nothing is at that URL" in response.text
    assert f'<a href="{PAGE}">{REPO}</a>' in response.text


def test_a_project_without_links_shows_no_archive_section(client: TestClient, login_as, submitted_project) -> None:
    member = login_as(MEMBER_SUB)
    project = submitted_project(member, title="Rover")

    login_as(REVIEWER_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Archived copies" not in response.text


TIMELINE = "https://stash.test/archives/timeline?url=https%3A%2F%2Fgithub.com%2Fsomeone%2Frover"


def _followed(db_session: Session, project, *, archives_count: int) -> None:
    """What the worker leaves once Stash follows the repository and has made `archives_count` copies."""
    [row] = stash_follows.for_project(db_session, project)
    row.action = None
    row.follow_id = "fol_4k8xJm2pN9qW"
    row.follow_state = "active"
    row.archives_count = archives_count
    row.timeline_url = TIMELINE
    db_session.flush()


def test_a_reviewer_sees_that_stash_follows_the_repository(
    client: TestClient, db_session: Session, login_as, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB), title="Rover", repo_url=REPO)
    _archived(db_session, project)
    _followed(db_session, project, archives_count=3)

    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Followed</span>" in response.text
    assert "3 copies" in response.text
    assert f'<a href="{TIMELINE.replace("&", "&amp;")}">Timeline</a>' in response.text


def test_a_follow_on_its_way_reads_as_pending(
    client: TestClient, db_session: Session, login_as, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB), title="Rover", repo_url=REPO)

    login_as(ADMIN_SUB)
    response = client.get(f"/projects/{project.id}")

    assert "Follow pending</span>" in response.text
    assert "0 copies" in response.text
    assert "Timeline" not in response.text


def test_the_team_does_not_see_the_follow(client: TestClient, db_session: Session, login_as, approved_project) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB), title="Rover", repo_url=REPO)
    _archived(db_session, project)
    _followed(db_session, project, archives_count=1)

    login_as(MEMBER_SUB)
    response = client.get(f"/projects/{project.id}")

    assert response.status_code == 200
    assert "Followed" not in response.text
    assert TIMELINE not in response.text


def test_a_follow_shows_once_even_without_an_archive_line_of_its_url(
    client: TestClient, db_session: Session, login_as, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB), title="Rover", repo_url=REPO)
    _followed(db_session, project, archives_count=2)
    for row in stash_archives.for_project(db_session, project):
        db_session.delete(row)  # no archive line for the followed URL
    db_session.flush()

    response = client.get(f"/projects/{project.id}")

    assert "Archived copies" in response.text
    assert response.text.count("Followed</span>") == 1
    assert "2 copies" in response.text
    assert "Repo, followed" in response.text


def test_a_reviewer_sees_the_last_copy_next_to_the_submitted_one(
    client: TestClient, db_session: Session, login_as, approved_project
) -> None:
    member = login_as(MEMBER_SUB)
    project = approved_project(member, login_as(REVIEWER_SUB), title="Rover", repo_url=REPO)
    _archived(db_session, project)
    [follow] = stash_follows.for_project(db_session, project)
    stash_archives.add_last(db_session, follow)
    db_session.flush()
    [last] = stash_archives.last_for_project(db_session, project)
    last.state, last.archive_status = StashArchiveState.ARCHIVED, "done"
    last.page_url = "https://stash.test/archives/last"
    db_session.flush()

    response = client.get(f"/projects/{project.id}")

    assert "Repo, last copy" in response.text
    assert f'<a href="https://stash.test/archives/last">{REPO}</a>' in response.text
    [submitted] = [row for row in stash_archives.for_project(db_session, project) if row.url == REPO]
    assert f'<a href="{submitted.page_url}">{REPO}</a>' in response.text

    login_as(MEMBER_SUB)
    assert "last copy" not in client.get(f"/projects/{project.id}").text
