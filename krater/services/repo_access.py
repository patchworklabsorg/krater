"""The repository access rule at submit: Krater refuses a GitHub repository link that Stash can't read.

Stash archives a private GitHub repository through pwlbot, Patchwork Labs' GitHub account. When Stash can't read
the repository a team submits, Krater refuses the submission and asks the team to invite pwlbot (or fix the link)
first. `docs/stash-integration.md`, "The access check at submit".

- **Which link.** The project's repository link (`repo_url`), when its host is GitHub. Other links (the demo, the
  other links, links in the answers) are not checked: they are often other people's work, and Stash allows only 20
  checks a minute, so Krater asks once per submit.
- **When.** At submit (a proposal, an amendment, a completion), never on a draft save: a draft can hold a repository
  the team hasn't shared yet. The route asks only when the submit could go through (`projects.may_submit`).
- **Fail open.** Only Stash's `needs_access` refuses the link. Everything else, and every failure to ask, takes it
  (`krater.stash.access`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import urlsplit

from krater.models import Project, ProjectRevision

GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})

#: Stash's answer that refuses a link (`krater.stash.access.NEEDS_ACCESS`).
_NEEDS_ACCESS = "needs_access"
#: The answers worth keeping: the others mean Krater couldn't ask, or Stash couldn't tell.
_CLEAR_ANSWERS = frozenset({_NEEDS_ACCESS, "readable"})


class AccessAnswer(Protocol):
    """`krater.stash.access.Access`: Stash's `result`, and the GitHub account to invite (`None` without one)."""

    result: str
    bot: str | None


def needs_access_message(bot: str | None) -> str:
    """The field error under a repository link Stash can't read. GitHub answers the same for a private repository
    and a missing one, so the message covers both. Without a bot, Stash reads public repositories only. Stash keeps a
    `needs_access` answer for 30 seconds, so an invitation can take up to a minute to count."""
    if bot:
        return (
            f"Krater can't read this repository. If it is private, invite {bot} (https://github.com/{bot}) to it "
            "with read access, then submit again (it can take up to a minute to count). If not, check the URL."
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


def url_to_check(project: Project) -> str | None:
    """The link to ask Stash about: the project's repository link when it is on GitHub, else `None`."""
    url = project.repo_url
    return url if url and is_github(url) else None


def refusal(url: str, answer: AccessAnswer) -> Refusal | None:
    """The `Refusal` when Stash's `answer` for `url` is `needs_access`, else `None` (the link is taken)."""
    if answer.result != _NEEDS_ACCESS:
        return None
    return Refusal(url=url, errors={"repo_url": needs_access_message(answer.bot)})


@dataclass(frozen=True)
class KnownAnswer:
    """The last clear answer kept for a draft's repository link, and when Stash gave it."""

    result: str
    bot: str | None
    at: datetime


def remember(draft: ProjectRevision, url: str, answer: AccessAnswer, *, now: datetime) -> bool:
    """Keep Stash's `answer` for `url` on `draft`, when it is a clear one. Whether it was kept."""
    if answer.result not in _CLEAR_ANSWERS:
        return False
    draft.repo_check = {"url": url, "result": answer.result, "bot": answer.bot, "at": now.isoformat()}
    return True


def last_known(project: Project, draft: ProjectRevision) -> KnownAnswer | None:
    """What Stash last said about the link `project` has now, or `None`: never asked, or the link changed since."""
    kept = draft.repo_check
    if not kept or kept["url"] != url_to_check(project):
        return None
    return KnownAnswer(kept["result"], kept["bot"], datetime.fromisoformat(kept["at"]))


__all__ = [
    "AccessAnswer",
    "KnownAnswer",
    "Refusal",
    "is_github",
    "last_known",
    "needs_access_message",
    "refusal",
    "remember",
    "url_to_check",
]
