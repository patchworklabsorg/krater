"""Which repository Krater asks Stash to follow, and what the project page says about the follow.

A follow makes Stash archive a URL again on a schedule until the follow ends (Stash's `docs/api.md`, "Follow a URL
over time"). Krater drives it: it follows a project's repository (`Project.repo_url`) while the project is approved
and the team works on it, and stops when the project is completed or withdrawn. Only the repository link is
followed; the demo and the other links get one archive each (`krater.services.stash_archives`).

`sync` works out what Stash should do and writes it on the project's `stash_follows` rows as `action`, in the
caller's transaction. The worker tells Stash later (`krater.stash.follows`); a member's request never waits on
Stash, and nothing fails because Stash is down. See `docs/stash-integration.md` "Following the repository".

Krater has no program or cohort end date, so it sends no `ends_at`: each start or renewal makes the follow last 90
days from that call (Stash's default), and the team's updates and amendments renew it.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.models import Project, ProjectStatus, StashFollow, StashFollowAction
from krater.services.stash_archives import archivable

#: The statuses in which the team works on an approved project: Stash follows its repository in these. A completed
#: or withdrawn project, and one not approved yet, has no follow.
FOLLOWED_STATUSES = frozenset(
    {ProjectStatus.APPROVED, ProjectStatus.PENDING_COMPLETION_REVIEW, ProjectStatus.COMPLETION_CHANGES_REQUESTED}
)

#: Stash's follow states in which Stash no longer archives. Krater starts such a follow again when it would start
#: it anyway (a renewal restarts a stopped follow). `missing` is Krater's own: Stash answered 404.
NOT_RUNNING_STATES = frozenset({"stopped", "ended", "missing"})


def followed_url(project: Project) -> str | None:
    """The URL Stash should follow for `project` now: its repository link while the team works on the approved
    project, else `None`."""
    if project.status not in FOLLOWED_STATUSES or not project.repo_url:
        return None
    return project.repo_url if archivable(project.repo_url) else None


def for_project(session: Session, project: Project, *, lock: bool = False) -> list[StashFollow]:
    """The project's follow rows, oldest first. `lock` takes them `FOR UPDATE` and reads them fresh, so a change
    waits for a worker that is telling Stash about one of them, and sees what Stash answered."""
    stmt = sa.select(StashFollow).where(StashFollow.project_id == project.id).order_by(StashFollow.seq)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return list(session.scalars(stmt))


def sync(session: Session, project: Project, *, renew: bool = False) -> None:
    """Bring the project's follows in line with the project: start one for the repository when the project is
    approved, stop the others (an old repository link, or every follow once the project is completed or withdrawn).
    `renew` asks Stash to move the end time of the running follow: the team posted an update or an amendment, so it
    still works on the project. A follow Stash has stopped or ended starts again whenever this runs. Call it in the
    transaction that changes the project; the worker sends what it decides."""
    session.flush()
    url = followed_url(project)
    rows = for_project(session, project, lock=True)
    for row in rows:
        if row.wanted and row.url != url:
            _stop(row)
    if url is None:
        return
    row = next((row for row in rows if row.url == url), None)
    if row is None:
        session.execute(
            insert(StashFollow)
            .values(project_id=project.id, url=url, wanted=True, action=StashFollowAction.RENEW)
            .on_conflict_do_nothing(constraint="uq_stash_follows_project_id_url")
        )
        return
    if not row.wanted or renew or row.follow_state in NOT_RUNNING_STATES or row.refused:
        _renew(row)


def _renew(row: StashFollow) -> None:
    row.wanted = True
    if row.action is not StashFollowAction.RENEW:
        # A renewal already waiting keeps its backoff, so a team that posts often doesn't hurry a Stash that is down.
        row.action = StashFollowAction.RENEW
        row.attempts = 0
        row.next_attempt_at = None


def _stop(row: StashFollow) -> None:
    row.wanted = False
    row.attempts = 0
    row.next_attempt_at = None
    # A follow Stash never confirmed has nothing to stop. If a request did reach Stash and its answer was lost, that
    # follow ends by itself after 90 days.
    row.action = StashFollowAction.STOP if row.follow_id is not None else None


@dataclass(frozen=True)
class FollowDisplay:
    """What the project page says about a follow: a short status with a badge tone (`good`, `info`, `bad`), how many
    archives Stash made, and the link to Stash's timeline of the URL."""

    label: str
    tone: str
    archives_count: int
    timeline_url: str | None


def display(row: StashFollow) -> FollowDisplay | None:
    """How the project page shows one follow, or `None` when there is nothing to show (a follow Krater dropped
    before Stash had it)."""
    if not row.wanted:
        if row.follow_id is None:
            return None
        label, tone = "Follow stopped", "info"
    elif row.refused:
        label, tone = "Not followable", "bad"
    elif row.follow_id is None:
        label, tone = "Follow pending", "info"
    elif row.follow_state == "active":
        label, tone = "Followed", "good"
    elif row.follow_state == "ended":
        label, tone = "Follow ended", "info"
    elif row.follow_state == "missing":
        label, tone = "Follow removed", "bad"
    else:
        label, tone = "Follow stopped", "info"
    return FollowDisplay(label=label, tone=tone, archives_count=row.archives_count, timeline_url=row.timeline_url)


def by_url(session: Session, project: Project) -> dict[str, FollowDisplay]:
    """What the page says about each of the project's follows, by URL, for the archive line of the same URL."""
    shown = {}
    for row in for_project(session, project):
        line = display(row)
        if line is not None:
            shown[row.url] = line
    return shown


__all__ = [
    "FOLLOWED_STATUSES",
    "NOT_RUNNING_STATES",
    "FollowDisplay",
    "by_url",
    "display",
    "followed_url",
    "for_project",
    "sync",
]
