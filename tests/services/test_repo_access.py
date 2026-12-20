"""`krater.services.repo_access`: which link the submit-time access check asks about, and what it says."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from krater.services import repo_access
from krater.services.actor import Actor
from krater.stash.access import NEEDS_ACCESS, NOT_CHECKED, READABLE, Access
from tests.factories import new_project

REPO = "https://github.com/someone/rover"


class FakeCheck:
    def __init__(self, answer: Access) -> None:
        self.answer = answer
        self.asked: list[str] = []

    def __call__(self, url: str) -> Access:
        self.asked.append(url)
        return self.answer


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


def test_needs_access_refuses_the_repository_link_and_names_pwlbot(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", repo_url=REPO)
    check = FakeCheck(Access(NEEDS_ACCESS, "pwlbot"))

    refusal = repo_access.check(project, check)

    assert check.asked == [REPO]
    assert refusal is not None
    assert refusal.errors == {
        "repo_url": "Krater can't read this repository. If it is private, invite pwlbot (https://github.com/pwlbot) "
        "to it with read access, then submit again. If not, check the URL."
    }
    assert refusal.message.startswith(f"{REPO}: Krater can't read this repository.")


def test_without_a_bot_the_message_does_not_ask_for_an_invitation(db_session: Session, member: Actor) -> None:
    project = new_project(db_session, member, title="Rover", repo_url=REPO)

    refusal = repo_access.check(project, FakeCheck(Access(NEEDS_ACCESS, None)))

    assert refusal is not None
    assert "pwlbot" not in refusal.errors["repo_url"]
    assert "make it public" in refusal.errors["repo_url"]


@pytest.mark.parametrize("result", [READABLE, NOT_CHECKED])
def test_other_answers_take_the_link(db_session: Session, member: Actor, result: str) -> None:
    project = new_project(db_session, member, title="Rover", repo_url=REPO)

    assert repo_access.check(project, FakeCheck(Access(result, "pwlbot"))) is None


@pytest.mark.parametrize("repo_url", [None, "https://gitlab.com/someone/rover"])
def test_only_a_github_repository_link_is_checked(db_session: Session, member: Actor, repo_url: str | None) -> None:
    project = new_project(db_session, member, title="Rover", repo_url=repo_url)
    check = FakeCheck(Access(NEEDS_ACCESS, "pwlbot"))

    assert repo_access.check(project, check) is None
    assert check.asked == []
