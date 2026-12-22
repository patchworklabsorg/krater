"""What would stop a submit now: the checklist on a draft's project page and edit page (docs/SPEC.md "Before you can
submit").

A submit checks the application's answers and the Submission Criteria box (`projects.application_errors`), the
submitter's Slack membership, their demographics answers in Weave, and whether Stash can read a GitHub repository
link. Until this list, a team saw these only when it pressed submit. Each item here is the same rule, read-only: it
changes nothing and locks nothing, and the submit still checks everything again.

- **Who.** The member looking: the Slack and demographics checks are the submitter's own, so one member who passes
  them can submit for the team.
- **Answers and the box** come from the draft as saved. The box is ticked on the submit form, so it is "done" only
  when this draft already has it (a refused submit keeps it).
- **Slack** follows the submit's gate: Weave's `slack_required` and `slack_member`, else Slack's own answer. If Slack
  can't be asked, the item says so rather than guessing.
- **Demographics** reads Weave's `demographics_answered` from the page's own directory lookup (`Actor`). A missing
  field doesn't block a submit, so it doesn't show as a blocker either.
- **The repository** is the one item that calls out (Stash, 20 checks a minute): the page never waits on it. It is
  `None` until asked, and the page loads it afterwards (`repository_item`), failing open as the submit does.

`checklist` is the one function: the admin list of drafts (`krater.services.drafts`) and the
reminder message (`krater.services.draft_reminders`) use it too.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from krater.models import Project, ProjectRevision, RevisionKind
from krater.services import repo_access, slack_membership
from krater.services.actor import Actor
from krater.services.projects import application_errors
from krater.slack import SlackClient
from krater.weave.links import demographics_form_url, profile_url

logger = logging.getLogger(__name__)

DONE = "done"
TODO = "todo"
#: Not known yet (the repository before the page asks) or couldn't be asked (Slack down): not a blocker on its own.
UNKNOWN = "unknown"

#: Stash's answer that refuses a link (`krater.stash.access.NEEDS_ACCESS`).
_NEEDS_ACCESS = "needs_access"
_READABLE = "readable"

#: What a team can still do after a submit, by the draft's kind (docs/SPEC.md "Proposal & review workflow"). Some teams
#: held their draft because they took a submit for their last chance.
_NOT_FINAL = {
    RevisionKind.PROPOSAL: (
        "Submitting isn't final, so it doesn't need to be perfect: you can still edit it while it's in review, and if "
        "reviewers ask for changes, you can submit it again."
    ),
    RevisionKind.AMENDMENT: (
        "Submitting isn't final: if reviewers turn it down, your project stays approved and you can send another "
        "amendment."
    ),
    RevisionKind.COMPLETION: (
        "Submitting isn't final: if reviewers ask for changes, you can edit the write-up and submit it again."
    ),
}


def not_final(kind: RevisionKind | None = None) -> str:
    """One line that says a submit isn't the last chance. `None` is a proposal that isn't saved yet."""
    return _NOT_FINAL[kind or RevisionKind.PROPOSAL]


@dataclass(frozen=True)
class Item:
    key: str
    state: str
    title: str
    detail: str = ""
    link: str | None = None
    link_text: str = ""

    @property
    def done(self) -> bool:
        return self.state == DONE


@dataclass(frozen=True)
class Checklist:
    items: tuple[Item, ...]

    @property
    def blockers(self) -> list[Item]:
        """What stops a submit now. The criteria box isn't one: it's ticked on the submit form itself."""
        return [item for item in self.items if item.state == TODO and item.key != "criteria"]

    @property
    def ready(self) -> bool:
        """Nothing Krater knows of stops a submit: tick the box and submit."""
        return not self.blockers

    def item(self, key: str) -> Item | None:
        return next((item for item in self.items if item.key == key), None)


def answers_item(project: Project, draft: ProjectRevision) -> Item:
    missing = {field for field in application_errors(project, draft) if field != "criteria_read"}
    if not missing:
        return Item("answers", DONE, "Every required answer is filled in")
    n = len(missing)
    return Item(
        "answers",
        TODO,
        f"{n} answer{'s' if n != 1 else ''} missing or too long",
        "Fill them in and save the draft.",
        link=f"/projects/{project.id}/edit?check=1",
        link_text="Show them",
    )


def slack_item(
    session: Session, slack_client: SlackClient | None, actor: Actor, *, slack_id: str | None = None
) -> Item:
    if actor.slack_required is False:
        return Item("slack", DONE, "Slack: not needed for you", "Your project's group doesn't use the Patchwork Slack.")
    if slack_client is None and actor.slack_member is None and (slack_id or actor.user.slack_user_id):
        # Only Slack could say, and the caller won't ask it (a page that lists many drafts).
        return Item("slack", UNKNOWN, "Slack: not checked", "Krater checks when you submit.")
    try:
        member = slack_membership.is_full_slack_member(
            session, slack_client, actor.user, weave_slack_member=actor.slack_member, slack_id=slack_id
        )
    except Exception as exc:  # noqa: BLE001 -- a page view: say it couldn't check, as the submit would refuse
        logger.warning("krater.submit_checks: Slack membership check failed (%s)", type(exc).__name__)
        return Item("slack", UNKNOWN, "Slack: couldn't check just now", "Krater checks again when you submit.")
    if member:
        return Item("slack", DONE, "You're a full member of the Patchwork Labs Slack")
    if actor.code_of_conduct_required is False:
        return Item(
            "slack",
            TODO,
            "You're still a guest in the Patchwork Labs Slack",
            "You're exempt from the code of conduct, so Weave can't make you a full member: ask a Slack admin to.",
        )
    return Item(
        "slack",
        TODO,
        "Join the Patchwork Labs Slack and accept the code of conduct",
        "Do it from your Weave profile. If your Slack account uses another email, link it there too.",
        link=profile_url(),
        link_text="Open Weave",
    )


def demographics_item(actor: Actor, *, return_to: str) -> Item:
    if actor.demographics_answered is False:
        return Item(
            "demographics",
            TODO,
            "Answer the demographics form in Weave",
            "Funders need these answers; Weave keeps them and never sends them to Krater. Weave brings you back here.",
            link=demographics_form_url(return_to),
            link_text="Answer the form",
        )
    return Item("demographics", DONE, "You've answered the demographics form")


def repository_item(project: Project, answer: repo_access.AccessAnswer | None) -> Item | None:
    """The repository item, or `None` when there's no GitHub link to check. `answer` is Stash's (`None`: not asked
    yet, so the page asks after it loads)."""
    url = repo_access.url_to_check(project)
    if url is None:
        return None
    if answer is None:
        return Item("repository", UNKNOWN, "Repository: checking whether Krater can read it")
    if answer.result == _NEEDS_ACCESS:
        return Item(
            "repository", TODO, "Krater can't read your repository", repo_access.needs_access_message(answer.bot)
        )
    if answer.result == _READABLE:
        return Item("repository", DONE, "Krater can read your repository")
    # Stash not set up, down, or busy: the submit takes the link unchecked too.
    return Item("repository", DONE, "Repository: not checked now", "Krater asks again when you submit.")


def criteria_item(draft: ProjectRevision) -> Item:
    if draft.criteria_read_at is not None:
        return Item("criteria", DONE, "You've ticked the Submission Criteria box")
    return Item("criteria", TODO, "Tick the Submission Criteria box when you submit")


def checklist(
    session: Session,
    slack_client: SlackClient | None,
    actor: Actor,
    project: Project,
    draft: ProjectRevision,
    *,
    return_to: str,
    repository: repo_access.AccessAnswer | None = None,
    slack_id: str | None = None,
) -> Checklist:
    """Everything a submit of `draft` by `actor` checks, read-only. `repository` is Stash's answer when the caller has
    one (`None`: not asked here). Without a `slack_client`, Slack isn't asked: only Weave's answer counts.
    `slack_id` is the member's Slack id in a directory record the caller just read and doesn't store: a submit stores
    it first, so the stored one may be behind."""
    items = [
        answers_item(project, draft),
        slack_item(session, slack_client, actor, slack_id=slack_id),
        demographics_item(actor, return_to=return_to),
    ]
    repo = repository_item(project, repository)
    if repo is not None:
        items.append(repo)
    items.append(criteria_item(draft))
    return Checklist(tuple(items))


__all__ = ["DONE", "TODO", "UNKNOWN", "Checklist", "Item", "checklist", "not_final", "repository_item"]
