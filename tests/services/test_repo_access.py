"""`krater.services.repo_access`: which link the submit-time access check asks about, and what it says. Also
`projects.may_submit`, the cheap guard before the check."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from krater.services import projects, repo_access
from krater.services.actor import Actor
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, READABLE, Access
from tests.factories import new_project

REPO = "https://github.com/someone/rover"
REFUSED = (
    "Krater can't read this repository. If it is private, invite pwlbot (https://github.com/pwlbot) to it with read "
    "access, then submit again (it can take up to a minute to count). If not, check the URL."
)


@pytest.mark.parametrize(
    ("url", "github"),
    [
        (REPO, True),
        ("https://www.github.com/someone/rover", True),
        ("https://GitHub.com/someone/rover", True),
        ("https://gitlab.com/someone/rover", False),
        ("https://someone.github.io/rover", False),
        ("https://github.com.evil.test/someone/rover", False),
    ],
)
def test_is_github(url: str, github: bool) -> None:
    assert repo_access.is_github(url) is github


def test_needs_access_refuses_the_repository_link_and_names_pwlbot() -> None:
    refusal = repo_access.refusal(REPO, Access(NEEDS_ACCESS, "pwlbot"))

    assert refusal is not None
    assert refusal.errors == {"repo_url": REFUSED}
    assert refusal.message == f"{REPO}: {REFUSED}"


def test_without_a_bot_the_message_does_not_ask_for_an_invitation() -> None:
    refusal = repo_access.refusal(REPO, Access(NEEDS_ACCESS, None))

    assert refusal is not None
    assert "pwlbot" not in refusal.errors["repo_url"]
    assert "make it public" in refusal.errors["repo_url"]


@pytest.mark.parametrize("result", [READABLE, NOT_CHECKED])
def test_other_answers_take_the_link(result: str) -> None:
    assert repo_access.refusal(REPO, Access(result, "pwlbot")) is None


@pytest.mark.parametrize(
    ("repo_url", "checked"), [(REPO, REPO), (None, None), ("https://gitlab.com/someone/rover", None)]
)
def test_only_a_github_repository_link_is_checked(
    db_session: Session, member: Actor, repo_url: str | None, checked: str | None
) -> None:
    project = new_project(db_session, member, title="Rover", repo_url=repo_url)

    assert repo_access.url_to_check(project) == checked


def test_may_submit_follows_the_team_and_the_state(db_session: Session, member: Actor, make_actor) -> None:
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=100)
    outsider = make_actor()

    assert projects.may_submit(project, member)
    assert not projects.may_submit(project, member, completion=True)  # a proposal draft, not a completion
    assert not projects.may_submit(project, outsider)

    projects.submit(db_session, member, project=project, criteria_read=True)
    assert not projects.may_submit(project, member)  # already submitted
