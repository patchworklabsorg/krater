"""The repository access rule at submit: Krater refuses a GitHub repository link that Stash can't read.

Stash archives a private GitHub repository through pwlbot, Patchwork Labs' GitHub account. When Stash can't read
the repository a team submits, Krater refuses the submission and asks the team to invite pwlbot (or fix the link)
first. `docs/stash-integration.md`, "The access check at submit".

- **Which link.** The project's repository link (`repo_url`), when its host is GitHub. Other links (the demo, the
  other links, links in the answers) are not checked: they are often other people's work, and Stash allows only 20
  checks a minute, so Krater asks once per submit.
- **When.** At submit (a proposal, an amendment, a completion), never on a draft save: a draft can hold a repository
  the team hasn't shared yet.
- **Fail open.** Only Stash's `needs_access` refuses the link. Everything else, and every failure to ask, takes it
  (`krater.stash.access`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from krater.models import Project

GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})

#: Stash's answer that refuses a link (`krater.stash.access.NEEDS_ACCESS`).
_NEEDS_ACCESS = "needs_access"


class AccessAnswer(Protocol):
    """`krater.stash.access.Access`: Stash's `result`, and the GitHub account to invite (`None` without one)."""

    result: str
    bot: str | None


def needs_access_message(bot: str | None) -> str:
    """The field error under a repository link Stash can't read. GitHub answers the same for a private repository
    and a missing one, so the message covers both. Without a bot, Stash reads public repositories only."""
    if bot:
        return (
            f"Krater can't read this repository. If it is private, invite {bot} (https://github.com/{bot}) to it "
            "with read access, then submit again. If not, check the URL."
        )
    return (
        "Krater can't read this repository. If it is private, make it public, then submit again. If not, check the URL."
    )


@dataclass(frozen=True)
class Refusal:
    """The repository link Stash can't read: `errors` maps the form field to its message."""

    url: str
    errors: dict[str, str]

    @property
    def message(self) -> str:
        """The message at the top of the page. It names the link, so it still makes sense after a redirect."""
        return f"{self.url}: {self.errors['repo_url']}"


def is_github(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    return host is not None and host.lower() in GITHUB_HOSTS


def check(project: Project, result: Callable[[str], AccessAnswer]) -> Refusal | None:
    """The `Refusal` when `result` (`krater.stash.access.AccessChecker.result`, or a fake in tests) answers
    `needs_access` for the project's GitHub repository link, else `None`. Asks at most once."""
    url = project.repo_url
    if not url or not is_github(url):
        return None
    answer = result(url)
    if answer.result != _NEEDS_ACCESS:
        return None
    return Refusal(url=url, errors={"repo_url": needs_access_message(answer.bot)})


__all__ = ["AccessAnswer", "Refusal", "check", "is_github", "needs_access_message"]
