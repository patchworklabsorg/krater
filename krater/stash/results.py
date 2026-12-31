"""The record sender: tells Stash about the staff-only archives of completed projects' results, so staff find them next
to the project's other archives. Stash gets the project, the file list with sizes and SHA-256, and the link to
`/admin/archives/{id}`: never a file, and never a presigned URL.

It reads `ResultArchive.state`, which `krater.services.result_archive` sets without a thought for Stash, and compares it
with `ResultArchive.stash_record`, what Stash has. So nothing in the archiving waits on Stash or can fail because of it,
and archives made before this code get their record too.

- `archived`, and Stash has no record: `PUT /api/v1/results/{project id}`, which makes or replaces it.
- `removed`, and Stash may have one: `DELETE`. A 404 `not_found` is done too.
- `stash_record` becomes `asked` before the PUT is sent: an answer that never came may still have made a record, so a
  removal after it sends the DELETE.
- No lock is held while Stash answers. The row is read again after, and a removal meanwhile is seen on the next turn.
- 413 and 422 on a PUT mean Stash won't take the record (more than 20,000 files, say): no retry, and the worker alerts.
  A removal still sends the DELETE: an earlier PUT may have got through without its answer.
- All else is tried again with backoff, and 401 and 429 stop the run. A record that keeps waiting opens the
  `stash_backlog` alert (`krater.services.ops_alerts`). A Stash without this API answers a bare 404: that waits
  `NO_API_WAIT` and never alerts.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ResultArchive, ResultArchiveFile, ResultArchiveState
from krater.stash.client import StashClient, StashResponse

logger = logging.getLogger(__name__)

#: `ResultArchive.stash_record`: what Stash has. Null: it was never asked.
ASKED, KEPT, REFUSED, GONE = "asked", "kept", "refused", "gone"

#: The most records one run sends. A file list can be megabytes, and projects rarely end at the same time.
MAX_PER_RUN = 5

#: How long a record waits for a Stash that doesn't have this API yet.
NO_API_WAIT = timedelta(hours=1)

#: Stash refuses a reference with a URL that has a query, since that can be a signed one. A title may well hold one.
#: ASCII, as Stash's own rule: only an ASCII space ends the URL.
_URL_QUERY = re.compile(r"(https?://[^\s?]*)\?\S*", re.IGNORECASE | re.ASCII)


@dataclass
class ResultRun:
    sent: int = 0  # records Stash made, replaced or removed
    retried: int = 0
    refused: int = 0
    # The answer that stopped the run (401, 429), or the last one that points at the setup (another 4xx).
    fault: StashResponse | None = None


def result_request(session: Session, archive: ResultArchive, *, base_url: str, patch: str) -> dict:
    """The JSON body for `PUT /api/v1/results/{project id}`. The reference is an archive request's, so a search in
    Stash for the project's title or a member's Patchwork ID finds the record too."""
    from krater.stash.sender import _team_subs  # the archive request's team rule, shared

    project = archive.project
    base = base_url.rstrip("/")
    files = session.execute(
        sa.select(ResultArchiveFile.name, ResultArchiveFile.size_bytes, ResultArchiveFile.sha256)
        .where(ResultArchiveFile.archive_id == archive.id)
        .order_by(ResultArchiveFile.name)
    )
    return {
        "url": f"{base}/admin/archives/{archive.id}",
        "reference": {
            "patch": patch,
            "project_title": _URL_QUERY.sub(r"\1", project.title),
            "submitter": project.submitter.weave_sub,
            "team": " ".join(_team_subs(project)),
            "project_url": f"{base}/projects/{project.id}",
        },
        "files": [{"name": name, "size_bytes": size, "sha256": sha256} for name, size, sha256 in files],
    }


def next_due(session: Session, now: datetime) -> ResultArchive | None:
    """Lock and return an archive whose state Stash doesn't know yet and that may be sent now, or `None`."""
    stmt = (
        sa.select(ResultArchive)
        .where(
            sa.or_(
                sa.and_(
                    ResultArchive.state == ResultArchiveState.ARCHIVED,
                    sa.or_(ResultArchive.stash_record.is_(None), ResultArchive.stash_record == ASKED),
                ),
                sa.and_(
                    ResultArchive.state == ResultArchiveState.REMOVED,
                    ResultArchive.stash_record.in_((ASKED, KEPT, REFUSED)),
                ),
            ),
            sa.or_(ResultArchive.stash_next_attempt_at.is_(None), ResultArchive.stash_next_attempt_at <= now),
        )
        .order_by(ResultArchive.stash_next_attempt_at.asc().nulls_first(), ResultArchive.created_at)
        .limit(1)
        .with_for_update(skip_locked=True, of=ResultArchive)
    )
    return session.scalars(stmt).first()


def _settle(row: ResultArchive, response: StashResponse, *, removing: bool) -> str:
    """Write a final answer on the row. Returns `sent`, `refused` or `retry`."""
    if removing:
        ok = response.status in (200, 204) or (response.status, response.error) == (404, "not_found")
    else:
        ok = response.status in (200, 201) and response.archive is not None
    if ok:
        row.stash_record = GONE if removing else KEPT
        row.stash_attempts, row.stash_next_attempt_at, row.stash_last_error = 0, None, None
        return "sent"
    row.stash_last_error = (response.error or response.body or f"HTTP {response.status}")[:500]
    if not removing and response.status in (413, 422):
        row.stash_record = REFUSED
        row.stash_attempts, row.stash_next_attempt_at = 0, None
        return "refused"
    return "retry"


def send(
    session: Session,
    client: StashClient,
    token: str,
    *,
    base_url: str,
    patch: str,
    now: Callable[[], datetime],
    backoff: Callable[[int], timedelta],
    retry_after: Callable[[StashResponse], timedelta],
) -> ResultRun:
    """Send up to `MAX_PER_RUN` due records, committing before and after each request."""
    run = ResultRun()
    for _ in range(MAX_PER_RUN):
        current = now()
        row = next_due(session, current)
        if row is None:
            session.commit()
            break
        row_id: uuid.UUID = row.id
        project_id = str(row.project_id)
        removing = row.state is ResultArchiveState.REMOVED
        body = None if removing else result_request(session, row, base_url=base_url, patch=patch)
        if not removing:
            row.stash_record = ASKED
        session.commit()

        if body is None:
            response = client.remove_result(project_id, token=token)
        else:
            response = client.put_result(project_id, token=token, **body)

        row = session.get(ResultArchive, row_id, populate_existing=True, with_for_update=True)
        assert row is not None
        outcome = _settle(row, response, removing=removing)
        no_api = response.status == 404 and response.error is None
        if outcome == "sent":
            run.sent += 1
        elif outcome == "refused":
            run.refused += 1
            logger.error(
                "stash refused the record of result archive %s: %s %s", row_id, response.status, row.stash_last_error
            )
        else:
            run.retried += 1
            if response.status == 429:
                # Not the row's fault: wait what Stash asks, and keep the backoff where it was.
                row.stash_next_attempt_at = current + retry_after(response)
            elif no_api:
                row.stash_next_attempt_at = current + NO_API_WAIT
            else:
                row.stash_attempts += 1
                row.stash_next_attempt_at = current + backoff(row.stash_attempts)
        session.commit()

        if outcome != "retry" or response.status is None or response.status >= 500 or no_api:
            continue
        if response.status >= 400:
            run.fault = response
        if response.status in (401, 429):
            break
    return run


__all__ = ["ASKED", "GONE", "KEPT", "MAX_PER_RUN", "REFUSED", "ResultRun", "next_due", "result_request", "send"]
