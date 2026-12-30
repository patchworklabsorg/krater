"""Which URLs of a submission Krater asks Stash to archive, and what the project page says about each.

Krater archives every link a team gives it: the project's repository (`Project.repo_url`), the demo of a completion
(`ProjectRevision.demo_url`), the revision's other links (`ProjectRevision.links`: slides, a paper, a video), each
http(s) link written in the revision's write-up (`TEXT_SOURCES`), and each link in a progress update. The published
work an update lists (`ProjectUpdate.links`) gets a new archive each time (`StashOutputArchive`). The other
answers (the summary, the team's past experience and the rest) are left out: their links point at earlier work and
outside sources, not at the project. `sync_project` and `sync_update` write one `stash_archives` row per project and
URL, in the caller's transaction, so a row exists exactly when the submission or update that carries the URL
commits. The worker asks Stash later (`krater.stash.sender`); a member's request never waits on Stash, and a
submission never fails because Stash is down. See `docs/stash-integration.md`.

Because they only add rows for URLs the project hasn't got yet, calling them again changes nothing, and a
resubmission with the same link adds nothing (Stash is idempotent on the same submission and URL anyway). That
also makes `backfill` safe to run more than once.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.models import (
    Project,
    ProjectRevision,
    ProjectStatus,
    ProjectUpdate,
    RevisionKind,
    StashArchive,
    StashArchiveState,
    StashFollow,
    StashLastArchive,
    StashOutputArchive,
)
from krater.services import repo_access

SOURCE_REPO = "repo_url"
SOURCE_DEMO = "demo_url"
SOURCE_LINKS = "links"
SOURCE_UPDATE = "update"
SOURCE_OUTPUT = StashOutputArchive.source
#: The revision's written answers whose links are archived too. Only the write-up describes the project itself; the
#: other answers link to a member's earlier work, a contest, a dataset and the like, which are not what the team
#: submits. Their labels stay in `SOURCE_LABELS` for the rows Krater added before.
TEXT_SOURCES = ("write_up",)

#: What the project page calls each source, for reviewers.
SOURCE_LABELS = {
    SOURCE_REPO: "Repo",
    SOURCE_DEMO: "Demo",
    SOURCE_LINKS: "Other link",
    SOURCE_UPDATE: "Update",
    SOURCE_OUTPUT: "Published work",
    "summary": "Summary",
    "experience": "Experience",
    "write_up": "Write-up",
    "affiliation_detail": "Contest or professor",
    "compute_use": "Compute use",
    "training_data": "Training data",
    "open_source_obstacles": "Open-source obstacles",
}

#: What the page calls the archive made after a follow stopped: the repository as the team left it.
LAST_LABEL = "Repo, last copy"

#: The most links Krater takes from the text of one revision or update, so a write-up full of citations can't flood
#: Stash. The fields (repo, demo, other links) are always archived.
MAX_TEXT_LINKS = 25
MAX_URL_LENGTH = 2048

# An http(s) URL in free text or Markdown. It stops at whitespace, quotes (straight and curly, as Word and Google
# Docs paste them), angle, square and curly brackets, and the full-width punctuation CJK keyboards type, so
# `[slides](https://...)`, `<https://...>`, `“https://...”` and `\url{https://...}` all give the bare URL; `_trim`
# drops what ends a sentence. A URL with full-width brackets in it (some CJK Wikipedia titles) is cut there: a
# trade-off for prose written with a CJK keyboard.
_STOP = "\\s<>\"'`\\[\\]{}\\\\“”‘’«»‹›「」『』【】（）《》〈〉，。、；：！？…"
_URL_IN_TEXT = re.compile(f"https?://[^{_STOP}]+", re.IGNORECASE)
_TRAILING = ".,;:!?*_~"

Link = tuple[str, str, ProjectRevision | None]


def _trim(url: str) -> str:
    """Drop the punctuation that ends a sentence or a Markdown link, and a closing parenthesis the URL didn't open
    (`(see https://x.org/a)`), but keep one it did (`https://en.wikipedia.org/wiki/Rover_(robot)`)."""
    while url:
        if url[-1] in _TRAILING or url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def archivable(url: str) -> bool:
    """An absolute http(s) URL Stash can take. A link with a user name or password in it is left out: Stash would
    keep the secret in its note and its copy."""
    try:
        parsed = urlparse(url)
        # urlparse refuses a host whose characters normalize to a separator (a full-width colon, say): not a link.
        hostname = parsed.hostname
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and bool(hostname)
        and "@" not in parsed.netloc
        and len(url) <= MAX_URL_LENGTH
    )


def urls_in_text(text: str) -> list[str]:
    """The absolute http(s) links in `text` (plain or Markdown), in order, without repeats. Relative links, such as
    the images Krater hosts for a write-up, are Krater's own and need no copy."""
    found: list[str] = []
    for match in _URL_IN_TEXT.finditer(text or ""):
        url = _trim(match.group(0))
        if archivable(url) and url not in found:
            found.append(url)
    return found


def _text_links(sources: Iterable[tuple[str, str]], revision: ProjectRevision | None) -> list[Link]:
    """The links in `sources`, each URL once (the first source that has it), at most `MAX_TEXT_LINKS`."""
    links: list[Link] = []
    seen: set[str] = set()
    for source, text in sources:
        for url in urls_in_text(text):
            if url in seen:
                continue
            if len(links) >= MAX_TEXT_LINKS:
                return links
            seen.add(url)
            links.append((source, url, revision))
    return links


def latest_submitted_revision(project: Project) -> ProjectRevision | None:
    """The newest revision the team has submitted, whatever came after it (an open draft, say)."""
    submitted = [revision for revision in project.revisions if revision.submitted_at is not None]
    return max(submitted, key=lambda revision: revision.number, default=None)


def submission_urls(project: Project, revision: ProjectRevision | None = None) -> list[Link]:
    """The `(source, url, revision)` links of a submitted revision, the current one unless `revision` is given: the
    repository link, the demo link of a completion, the other links, then the links written in its write-up. A
    draft's links wait until it is submitted, so a reviewer sees archives of what was actually sent in."""
    if revision is None:
        revision = project.current_revision
    if revision is None or revision.submitted_at is None:
        return []
    links: list[Link] = []
    # The repository link lives on the project, so an open draft may already have changed it: only the current
    # revision, when it is submitted, is sure to carry `project.repo_url`.
    if project.repo_url and revision is project.current_revision:
        links.append((SOURCE_REPO, project.repo_url, revision))
    if revision.kind is RevisionKind.COMPLETION and revision.demo_url:
        links.append((SOURCE_DEMO, revision.demo_url, revision))
    links.extend((SOURCE_LINKS, url, revision) for url in revision.links or [])
    links.extend(_text_links(((field, getattr(revision, field)) for field in TEXT_SOURCES), revision))
    return links


def _insert(session: Session, project: Project, links: list[Link]) -> int:
    """Add a pending row for each link the project has no row for yet; the first source of a URL wins."""
    if not links:
        return 0
    values = []
    seen: set[str] = set()
    for source, url, revision in links:
        if url in seen:
            continue
        seen.add(url)
        values.append(
            {
                "project_id": project.id,
                "revision_id": revision.id if revision is not None else None,
                "url": url,
                "source": source,
                "state": StashArchiveState.PENDING,
            }
        )
    stmt = (
        insert(StashArchive)
        .values(values)
        .on_conflict_do_nothing(constraint="uq_stash_archives_project_id_url")
        .returning(StashArchive.id)
    )
    return len(session.execute(stmt).all())


def sync_project(session: Session, project: Project, revision: ProjectRevision | None = None) -> int:
    """Add a pending `stash_archives` row for each submitted URL the project hasn't got a row for, and ask again
    for a URL whose archive failed because of the link (`StashArchive.submitter_can_fix`) when a newer revision
    carries the same URL: the team was told to fix the link and resubmit, so the resubmission is the signal.
    Returns how many rows were added or asked again. Call it in the transaction that submits the revision.
    `revision` is for `backfill`: a submitted revision other than the current one."""
    links = submission_urls(project, revision)
    changed = _insert(session, project, links)
    revisions = {url: (source, revision) for source, url, revision in links if revision is not None}
    if not revisions:
        return changed
    for row in for_project(session, project):
        source, revision = revisions.get(row.url, (None, None))
        # A row from an update has no revision: a submission that carries its URL may ask again too.
        if revision is None or row.revision_id == revision.id or not _asks_again(row):
            continue
        _reset_for_new_request(row, revision)
        row.source = source  # a link first posted in an update is now the submission's
        changed += 1
    return changed


def sync_update(session: Session, update: ProjectUpdate) -> int:
    """Add a pending row for each piece of published work the update lists, and for each other link in its body and a
    top-up's reason that the project has no row for yet. Returns how many were added. Call it in the transaction that
    posts the update; again, it adds nothing."""
    project = session.get(Project, update.project_id)
    if project is None:
        return 0
    texts = ((SOURCE_UPDATE, update.body), (SOURCE_UPDATE, update.topup_reason or ""))
    outputs = set(update.links or [])
    mentioned = [link for link in _text_links(texts, None) if link[1] not in outputs]
    return _insert_outputs(session, update) + _insert(session, project, mentioned)


def _insert_outputs(session: Session, update: ProjectUpdate) -> int:
    # A row Stash hasn't been asked about yet will copy the work as it is then, so it covers this update too.
    waiting = set(
        session.scalars(
            sa.select(StashOutputArchive.url).where(
                StashOutputArchive.project_id == update.project_id,
                StashOutputArchive.state == StashArchiveState.PENDING,
            )
        )
    )
    urls = [url for url in update.links or [] if url not in waiting]
    if not urls:
        return 0
    stmt = (
        insert(StashOutputArchive)
        .values(
            [
                {
                    "project_id": update.project_id,
                    "update_id": update.id,
                    "url": url,
                    "state": StashArchiveState.PENDING,
                }
                for url in urls
            ]
        )
        .on_conflict_do_nothing(constraint="uq_stash_output_archives_update_id_url")
        .returning(StashOutputArchive.id)
    )
    return len(session.execute(stmt).all())


#: Projects with nothing submitted to archive, or nobody left to review them.
_NOT_BACKFILLED = (ProjectStatus.DRAFT, ProjectStatus.WITHDRAWN)


def backfill(session: Session) -> int:
    """Add rows for every link of every submitted project and of its updates, for projects submitted before Krater
    archived these links. Safe to run again: it adds only what is missing. Returns how many rows it added. The
    caller commits; the worker sends the rows, oldest first."""
    added = 0
    projects = session.scalars(
        sa.select(Project).where(Project.status.not_in(_NOT_BACKFILLED)).order_by(Project.created_at)
    )
    for project in projects:
        revision = latest_submitted_revision(project)
        if revision is not None:
            added += _insert(session, project, submission_urls(project, revision))
        updates = session.scalars(
            sa.select(ProjectUpdate).where(ProjectUpdate.project_id == project.id).order_by(ProjectUpdate.created_at)
        )
        for update in updates:
            added += sync_update(session, update)
    return added


def _asks_again(row: StashArchive) -> bool:
    return row.state is StashArchiveState.ARCHIVED and row.archive_final and row.submitter_can_fix


def _reset_for_new_request(row: StashArchive, revision: ProjectRevision) -> None:
    """Back to pending, as a new request for the new revision: the sender keys the request on the revision, so
    Stash makes a new archive instead of answering with the failed one."""
    row.revision_id = revision.id
    row.state = StashArchiveState.PENDING
    row.archive_id = None
    row.page_url = None
    row.archive_status = None
    row.archive_completed_at = None
    row.problem_code = row.problem_hint = row.problem_message = None
    row.requested_at = row.refresh_due_at = None
    row.attempts = 0
    row.next_attempt_at = None
    row.last_status = None
    row.last_error = None


def add_last(session: Session, follow: StashFollow) -> None:
    """Ask Stash for one last archive of the repository whose `follow` Stash has just stopped. A follow waits for the
    pushes to stop before it archives, so a push shortly before the stop is in no archive yet. Call it once for each
    stop, in the transaction that records it."""
    session.add(StashLastArchive(project_id=follow.project_id, url=follow.url))


def last_for_project(session: Session, project: Project) -> list[StashLastArchive]:
    """The project's last archives, one for each stopped follow, oldest first."""
    stmt = sa.select(StashLastArchive).where(StashLastArchive.project_id == project.id).order_by(StashLastArchive.seq)
    return list(session.scalars(stmt))


def outputs_for_project(session: Session, project: Project) -> list[StashOutputArchive]:
    """The archives of the published work the project's updates list, oldest first."""
    stmt = (
        sa.select(StashOutputArchive)
        .where(StashOutputArchive.project_id == project.id)
        .order_by(StashOutputArchive.seq)
    )
    return list(session.scalars(stmt))


def for_project(session: Session, project: Project) -> list[StashArchive]:
    """The project's archive rows, oldest first."""
    stmt = sa.select(StashArchive).where(StashArchive.project_id == project.id).order_by(StashArchive.seq)
    return list(session.scalars(stmt))


def cancel_pending(session: Session, project: Project) -> int:
    """Mark the project's rows that Stash hasn't been asked about yet as `skipped`, so the sender never asks:
    nobody reviews a withdrawn project, so its links need no copy. Rows Stash already has stay. Returns how many
    rows were skipped. Call it in the transaction that withdraws the project."""
    skipped = 0
    for table in (StashArchive, StashOutputArchive):
        stmt = (
            sa.update(table)
            .where(table.project_id == project.id, table.state == StashArchiveState.PENDING)
            .values(state=StashArchiveState.SKIPPED, next_attempt_at=None)
        )
        skipped += session.execute(stmt).rowcount or 0
    return skipped


@dataclass(frozen=True)
class ArchiveDisplay:
    """One line on the project page: the link that was submitted, the Stash page (once there is one), a
    short status with a badge tone (`good`, `info`, `bad`), and, when a capture failed, Stash's hint on what
    went wrong (`detail`) with its error code."""

    url: str
    source: str
    page_url: str | None
    label: str
    tone: str
    detail: str | None = None
    problem_code: str | None = None


#: What each Stash archive status reads as on the page.
_STATUS_LABELS = {
    None: ("Archiving", "info"),
    "queued": ("Archiving", "info"),
    "running": ("Archiving", "info"),
    "done": ("Archived", "good"),
    "partial": ("Partly archived", "info"),
    "failed": ("Archive failed", "bad"),
    "missing": ("Archive removed", "bad"),
}

#: What a `partial` or `failed` archive reads as when Stash says why (its `problem.code`). The codes the member
#: can act on get the loud tone, the ones nobody here can act on stay informational.
_PROBLEM_LABELS = {
    "not_public": ("Link is private", "bad"),
    "not_found": ("Link is dead", "bad"),
    "blocked": ("Site refused the archiver", "info"),
    "too_large": ("Too large to archive", "info"),
    "timeout": ("Archive timed out", "info"),
}


def display(row: StashArchive | StashLastArchive | StashOutputArchive) -> ArchiveDisplay:
    """How the project page shows one row."""
    detail = problem_code = None
    if row.state is StashArchiveState.PENDING:
        label, tone = "Archive pending", "info"
    elif row.state is StashArchiveState.FAILED:
        label, tone = "Not archivable", "bad"
    elif row.state is StashArchiveState.SKIPPED:
        label, tone = "Not archived", "info"
    elif row.archive_status in ("partial", "failed") and row.problem_code:
        label, tone = _PROBLEM_LABELS.get(row.problem_code, _STATUS_LABELS[row.archive_status])
        detail, problem_code = row.problem_hint, row.problem_code
    else:
        label, tone = _STATUS_LABELS.get(row.archive_status, ("Archiving", "info"))
    return ArchiveDisplay(
        url=row.url,
        source=LAST_LABEL if isinstance(row, StashLastArchive) else SOURCE_LABELS.get(row.source, row.source),
        page_url=row.page_url,
        label=label,
        tone=tone,
        detail=detail,
        problem_code=problem_code,
    )


#: What the team reads for a problem it can fix. Stash's own hint speaks to a Stash user ("run the archive
#: again"); the team has no Stash account and fixes the link by resubmitting.
_TEAM_HINTS = {
    "not_public": "This link needs a sign-in or a share. Make it public, or send a public URL.",
    "not_found": "Nothing is at this link. Send the right URL.",
}


#: What the team reads for published work besides `_TEAM_HINTS`. The team can host the work elsewhere, or tell us.
_OUTPUT_HINTS = {
    "private_address": "This link leads to a private network. Send a public URL.",
    "too_large": "This is larger than our backup takes. Keep it online, and tell a reviewer.",
}
_REFUSED_HINT = "We can't copy this address. Send a full public URL."

#: How long the team hears of a link that couldn't be copied, from the update that listed it. A mistyped link that
#: the team has replaced can't be taken back, so its notice must end by itself.
OUTPUT_PROBLEM_WINDOW = timedelta(days=30)


def output_problems_for_team(session: Session, project: Project) -> list[ArchiveDisplay]:
    """The published work Stash couldn't copy for a reason the team can act on: the newest archive of each URL its
    updates list, for `OUTPUT_PROBLEM_WINDOW`. Listing the URL again replaces the notice with the new archive's."""
    newest = {row.url: row for row in outputs_for_project(session, project)}
    since = datetime.now(UTC) - OUTPUT_PROBLEM_WINDOW
    shown = []
    for row in newest.values():
        if row.created_at < since:
            continue
        line = display(row)
        if row.state is StashArchiveState.FAILED:
            shown.append(replace(line, detail=_REFUSED_HINT))
        elif line.problem_code in _TEAM_HINTS:
            shown.append(replace(line, detail=_team_hint(row)))
        elif line.problem_code in _OUTPUT_HINTS:
            shown.append(replace(line, detail=_OUTPUT_HINTS[line.problem_code]))
    return shown


def problems_for_team(session: Session, project: Project) -> list[ArchiveDisplay]:
    """The archives whose problem the team can fix (`StashArchive.submitter_can_fix`): a private link, or a link
    that leads nowhere, among the links the project submits today. The project page tells the team about these,
    in Krater's words, and about nothing else from Stash."""
    current = {url for _, url, _ in submission_urls(project)}
    shown = []
    for row in for_project(session, project):
        if row.url not in current:
            continue
        line = display(row)
        if line.problem_code in _TEAM_HINTS:
            shown.append(replace(line, detail=_team_hint(row)))
    return shown


#: The GitHub account Stash reads private repositories with (Stash's `docs/deploy.md`).
_GITHUB_BOT = "pwlbot"

_PRIVATE_REPO_HINT = (
    f"Stash can't read this repository. If it is private, invite {_GITHUB_BOT} (https://github.com/{_GITHUB_BOT}) "
    "to it with read access, or make it public, then send it again."
)


def _team_hint(row: StashArchive | StashOutputArchive) -> str:
    """The team's sentence for a problem it can fix. A private GitHub repository gets the pwlbot invitation, but
    only when Stash has a GitHub token: its own hint then names pwlbot (Stash's `docs/api.md`)."""
    if row.problem_code == "not_public" and repo_access.is_github(row.url) and _GITHUB_BOT in (row.problem_hint or ""):
        return _PRIVATE_REPO_HINT
    return _TEAM_HINTS[row.problem_code]


__all__ = [
    "LAST_LABEL",
    "MAX_TEXT_LINKS",
    "SOURCE_DEMO",
    "SOURCE_LABELS",
    "SOURCE_LINKS",
    "SOURCE_OUTPUT",
    "SOURCE_REPO",
    "SOURCE_UPDATE",
    "TEXT_SOURCES",
    "archivable",
    "ArchiveDisplay",
    "add_last",
    "backfill",
    "cancel_pending",
    "display",
    "for_project",
    "last_for_project",
    "latest_submitted_revision",
    "output_problems_for_team",
    "outputs_for_project",
    "submission_urls",
    "sync_project",
    "sync_update",
    "urls_in_text",
]
