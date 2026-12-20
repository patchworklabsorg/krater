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

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.models import Project, ProjectStatus, StashArchive, StashFollow, StashFollowAction
from krater.services.stash_archives import SOURCE_REPO, archivable

#: The statuses in which the team works on an approved project: Stash follows its repository in these. A completed
#: or withdrawn project, and one not approved yet, has no follow.
FOLLOWED_STATUSES = frozenset(
    {ProjectStatus.APPROVED, ProjectStatus.PENDING_COMPLETION_REVIEW, ProjectStatus.COMPLETION_CHANGES_REQUESTED}
)

#: Stash's follow states in which Stash no longer archives. Krater starts such a follow again when it would start
#: it anyway, except one stopped at the archive limit. `missing` is Krater's own: Stash answered 404.
NOT_RUNNING_STATES = frozenset({"stopped", "ended", "missing"})

# The query parameters Stash drops when it normalizes a URL (its `UrlNormalizer::TRACKING`).
_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_cid$|mc_eid$|igshid$|si$)")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalized(url: str) -> str:
    """The URL in the form Stash keys a follow on (Stash's `UrlNormalizer`): lowercase scheme and host, no default
    port, no fragment, no tracking parameters, the other parameters sorted, and no trailing slash on a path that
    isn't "/". Two URLs with the same form are one follow in Stash, so Krater treats them as one too."""
    try:
        parts = urlsplit(url.strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return url.strip()
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return url.strip()
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    pairs = sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(key)
    )
    path = parts.path.removesuffix("/") if len(parts.path) > 1 else parts.path
    return urlunsplit((scheme, netloc, path or "/", urlencode(pairs), ""))


def _last_submitted_repo(session: Session, project: Project) -> str | None:
    """The repository link of the project's last submission, from its archive row (the repository link lives on the
    project, so an open draft may have changed `repo_url`; the archive row keeps what was submitted). `None` when
    the project has no such row."""
    url = session.scalar(
        sa.select(StashArchive.url)
        .where(StashArchive.project_id == project.id, StashArchive.source == SOURCE_REPO)
        .order_by(StashArchive.seq.desc())
        .limit(1)
    )
    return url if url is not None and archivable(url) else None


def backfill(session: Session) -> int:
    """Start the follows of projects approved before Krater followed repositories: `sync` each project in a
    followed status. Safe to run again: `sync` adds nothing a project already has. Returns how many rows it added.
    The caller commits; the worker sends them."""
    before = session.scalar(sa.select(sa.func.count()).select_from(StashFollow)) or 0
    projects = session.scalars(
        sa.select(Project).where(Project.status.in_(FOLLOWED_STATUSES)).order_by(Project.created_at)
    )
    for project in projects:
        sync(session, project)
    session.flush()
    return (session.scalar(sa.select(sa.func.count()).select_from(StashFollow)) or 0) - before


def _draft_open(project: Project) -> bool:
    current = project.current_revision
    return current is not None and current.submitted_at is None


def followed_url(project: Project) -> str | None:
    """The repository link Stash should follow for `project` from its current state: the repository while the team
    works on the approved project, else `None`. `sync` keeps the current follow while a draft is open, because a
    draft may already have changed `repo_url` and nobody has reviewed that yet."""
    if project.status not in FOLLOWED_STATUSES or not project.repo_url:
        return None
    return project.repo_url if archivable(project.repo_url) else None


def for_project(session: Session, project: Project, *, lock: bool = False) -> list[StashFollow]:
    """The project's follow rows, oldest first. `lock` takes them `FOR UPDATE` and reads them fresh. The worker
    never holds these locks across a request to Stash, so the wait is a short database one."""
    stmt = sa.select(StashFollow).where(StashFollow.project_id == project.id).order_by(StashFollow.seq)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return list(session.scalars(stmt))


def at_archive_limit(row: StashFollow) -> bool:
    """Whether Stash stopped the follow at its archive limit. A renewal doesn't start such a follow again (Stash
    answers it with the stopped follow), so Krater doesn't ask."""
    return row.follow_state == "stopped" and row.stop_reason == "archive_limit"


def sync(session: Session, project: Project, *, renew: bool = False) -> None:
    """Bring the project's follows in line with the project: start one for the repository when the project is
    approved, stop the others (an old repository link, or every follow once the project is completed or withdrawn).
    `renew` asks Stash to move the end time of the running follow: the team posted an update or an amendment, so it
    still works on the project. A follow Stash has stopped or ended starts again whenever this runs, except one
    stopped at Stash's archive limit. While a draft is open the follow stays on the repository it has: the draft's
    repository link counts once the draft is submitted. Call it in the transaction that changes the project; the
    worker sends what it decides."""
    session.flush()
    rows = for_project(session, project, lock=True)
    wanted = [row for row in rows if row.wanted]
    if project.status not in FOLLOWED_STATUSES:
        url = None
    elif _draft_open(project):
        url = wanted[-1].url if wanted else _last_submitted_repo(session, project)
        if url is None:
            return
    else:
        url = followed_url(project)

    key = normalized(url) if url is not None else None
    same = [row for row in rows if key is not None and normalized(row.url) == key]
    keep = next((row for row in reversed(same) if row.wanted), same[-1] if same else None)
    for row in wanted:
        if row is not keep:
            _stop(row)
    if url is None:
        return
    if keep is None:
        session.execute(
            insert(StashFollow)
            .values(project_id=project.id, url=url, wanted=True, action=StashFollowAction.RENEW)
            .on_conflict_do_nothing(constraint="uq_stash_follows_project_id_url")
        )
        return
    gave_up = keep.follow_id is None and keep.action is None and not keep.refused
    if not keep.wanted or renew or keep.follow_state in NOT_RUNNING_STATES or gave_up:
        _renew(keep)


def _renew(row: StashFollow) -> None:
    row.wanted = True
    if row.refused:
        return  # Stash refused this URL: it stays refused until the repository link changes
    if at_archive_limit(row):
        if row.action is StashFollowAction.STOP:
            row.action = None
        return
    if row.action is not StashFollowAction.RENEW:
        # A renewal already waiting keeps its backoff, so a team that posts often doesn't hurry a Stash that is down.
        row.action = StashFollowAction.RENEW
        row.attempts = 0
        row.next_attempt_at = None


def _stop(row: StashFollow) -> None:
    # A follow Stash confirmed is stopped by its id. One Krater asked for without an answer (a lost answer, a
    # request still on its way, or a 200 without a follow) may exist in Stash too: the worker looks it up by URL.
    asked = row.follow_id is not None or row.asked_without_answer
    row.wanted = False
    row.attempts = row.empty_answers = 0
    row.next_attempt_at = None
    row.action = StashFollowAction.STOP if asked else None
    if row.last_status in (413, 422):
        # The refusal was for that time: if the project comes back to this link, ask again.
        row.last_status = row.last_error = None


@dataclass(frozen=True)
class FollowDisplay:
    """What the project page says about a follow: the followed URL, a short status with a badge tone (`good`,
    `info`, `bad`), how many archives Stash made, and the link to Stash's timeline of the URL."""

    url: str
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
    elif at_archive_limit(row):
        label, tone = "Archive limit reached", "info"
    elif row.action is StashFollowAction.RENEW and not (row.follow_id and row.follow_state == "active"):
        label, tone = "Follow pending", "info"  # asked, and Stash hasn't confirmed a running follow yet
    elif row.follow_id is None:
        label, tone = "Not followed", "bad"  # Krater gave up: Stash kept answering without a follow
    elif row.follow_state == "active":
        label, tone = "Followed", "good"
    elif row.follow_state == "ended":
        label, tone = "Follow ended", "info"
    elif row.follow_state == "missing":
        label, tone = "Follow removed", "bad"
    else:
        label, tone = "Follow stopped", "info"
    return FollowDisplay(
        url=row.url, label=label, tone=tone, archives_count=row.archives_count, timeline_url=row.timeline_url
    )


def lines(session: Session, project: Project) -> list[FollowDisplay]:
    """The project's follows as the page lists them, oldest first, each once."""
    return [line for line in (display(row) for row in for_project(session, project)) if line is not None]


__all__ = [
    "FOLLOWED_STATUSES",
    "NOT_RUNNING_STATES",
    "FollowDisplay",
    "at_archive_limit",
    "backfill",
    "display",
    "followed_url",
    "for_project",
    "lines",
    "normalized",
    "sync",
]
