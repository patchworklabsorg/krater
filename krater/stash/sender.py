"""The sender: asks Stash to archive the `stash_archives` and `stash_output_archives` rows the services wrote and the
`stash_last_archives` rows of stopped follows, oldest first, one row per transaction, and then refreshes the status of
the archives Stash is still working on.

Rules (see `docs/stash-integration.md`, "Delivery"):

- Each row is taken with `SELECT ... FOR UPDATE SKIP LOCKED`, so two workers never ask for the same URL twice.
- 201 and 200 mean archived: the row keeps Stash's archive id and page URL. 5xx (including 503
  `weave_unavailable`) and network errors are retried with backoff. 429 waits `Retry-After` and counts no attempt,
  and stops the run: the limit is per token, so every later request would get it too. 401 and 403 are retried
  too, but they are a configuration error: the run stops and logs it. 422 and 413 fail for good: the URL can't be
  archived.
- A member's request never waits on Stash, and a submission never fails because Stash is down: the rows wait.
- An event from Stash (`krater.services.stash_events`) only makes a row due for the same read-back, at the next run.
- The same run sends the follows' actions first and reads the running follows back (`krater.stash.follows`), within
  the same budget: at most `limit` requests that change something and `limit` reads.
- Last, it sends the records of completed projects' results (`krater.stash.results`), a few a run.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import StashArchive, StashArchiveState, StashLastArchive, StashOutputArchive
from krater.models.stash_archive import FINAL_ARCHIVE_STATUSES
from krater.services import stash_events
from krater.stash import follows, results
from krater.stash.client import StashClient, StashResponse
from krater.weave import WeaveClient, WeaveUnavailableError

logger = logging.getLogger(__name__)

#: The first retry waits this long; each later one waits twice as long, up to `MAX_BACKOFF`.
BASE_BACKOFF = timedelta(seconds=30)
MAX_BACKOFF = timedelta(hours=1)

#: What a 429 without a usable `Retry-After` waits.
DEFAULT_RETRY_AFTER = timedelta(seconds=60)

#: An archive is asked about again only after this long without a change: Stash needs at least this long for a
#: capture, and a run never re-reads what it just created.
REFRESH_MIN_AGE = timedelta(seconds=60)

#: The `reference.patch` Krater sends: Stash shows it on the archive page, and Quilt knows Krater by this name too.
PATCH = "ganymede"

#: A row the sender asks Stash about: a submitted link, published work an update lists, or the last archive after a
#: stopped follow.
type Row = StashArchive | StashLastArchive | StashOutputArchive

#: The tables it reads. It sends the last archives and the published work first: there are few of them, and what they
#: keep can change while they wait.
TABLES = (StashLastArchive, StashOutputArchive, StashArchive)


class Outcome(Enum):
    ARCHIVED = "archived"
    RETRY = "retry"
    RETRY_CONFIG = "retry_config"  # 401/403: retry later, but stop this run, and tell an operator
    RATE_LIMITED = "rate_limited"  # 429: wait `Retry-After`, no attempt counted, stop this run
    FAILED = "failed"


def classify(response: StashResponse) -> Outcome:
    """What one answer from Stash means for the row."""
    status = response.status
    if status in (200, 201):
        # A 2xx without an archive body is not the contract: treat it as a transient fault and ask again.
        return Outcome.ARCHIVED if response.archive is not None else Outcome.RETRY
    if status is None or status >= 500:
        return Outcome.RETRY
    if status == 429:
        return Outcome.RATE_LIMITED
    if status in (401, 403):
        return Outcome.RETRY_CONFIG
    if status in (413, 422):
        return Outcome.FAILED
    # Anything else (a 404 from a wrong KRATER_STASH_URL, a 400 from a proxy) is not the URL's fault.
    return Outcome.RETRY_CONFIG


def backoff(attempts: int) -> timedelta:
    """How long to wait after the `attempts`-th failed attempt."""
    return min(BASE_BACKOFF * (2 ** max(attempts - 1, 0)), MAX_BACKOFF)


@dataclass
class DeliveryResult:
    archived: int = 0
    retried: int = 0
    failed: int = 0
    refreshed: int = 0
    follows_sent: int = 0  # follow starts, renewals and stops Stash took
    follows_retried: int = 0
    follows_refreshed: int = 0  # follows read back whose state or count changed
    # Why the follow part stopped early while the archives went on: `unavailable` (Stash has no follow API), `down`
    # (5xx or no answer, several times in a row) or `http_<status>` (a configuration error).
    follows_stopped: str | None = None
    results_sent: int = 0  # records of result archives Stash made or removed
    results_retried: int = 0
    results_fault: str | None = None  # `http_<status>` or `refused`: a record that waits on a person
    stopped: str | None = None  # why the run stopped early, if it did


def _utcnow() -> datetime:
    return datetime.now(UTC)


def archive_request(row: Row, *, base_url: str) -> dict:
    """The JSON body for `POST /api/v1/archives`: the URL, a note for the archive page, and the reference that makes
    the request idempotent (its `submission`, from the row). The note and the reference name the project and its team,
    the lead first, by Patchwork ID only (docs/weave-integration.md "Member data"), so a search in Stash for a
    project's title, its id or a member's Patchwork ID finds every archive of it."""
    project = row.project
    team = _team_subs(project)
    return {
        "url": row.url,
        # The title is cut, after escaping, so a long one never pushes the team out of the note's 2000 characters.
        "note": f"Ganymede project {repr(project.title)[:200]} ({row.source}, {project.id}). Team: {', '.join(team)}."[
            :2000
        ],
        "reference": {
            "patch": PATCH,
            "submission": row.submission,
            "project": str(project.id),
            "project_title": project.title,
            "revision": str(row.revision_id) if row.revision_id is not None else "",
            "source": row.source,
            "submitter": project.submitter.weave_sub,
            "team": " ".join(team),
            "project_url": f"{base_url.rstrip('/')}/projects/{project.id}",
        },
    }


def _team_subs(project) -> list[str]:
    """The team's Patchwork IDs: the lead, then the members who accepted, as `teams.team_user_ids` orders them."""
    subs = [project.submitter.weave_sub]
    for member in project.members:
        if member.accepted and member.user.weave_sub not in subs:
            subs.append(member.user.weave_sub)
    return subs


def next_row(session: Session, now: datetime) -> Row | None:
    """Lock and return the oldest pending row that may be sent now, or `None`."""
    for table in TABLES:
        stmt = (
            sa.select(table)
            .where(
                table.state == StashArchiveState.PENDING,
                sa.or_(table.next_attempt_at.is_(None), table.next_attempt_at <= now),
            )
            .order_by(table.seq)
            .limit(1)
            .with_for_update(skip_locked=True, of=table)
        )
        row = session.scalars(stmt).first()
        if row is not None:
            return row
    return None


def next_unfinished(session: Session, exclude: set, *, now: datetime) -> Row | None:
    """Lock and return an archived row to read back, least recently updated first: one whose archive Stash hasn't
    finished and that nothing touched for `REFRESH_MIN_AGE`, or one an event from Stash made due. Every table
    gets its turn: an archive can stay unfinished for a long time."""
    due: list[Row] = []
    for table in TABLES:
        stmt = (
            sa.select(table)
            .where(
                table.state == StashArchiveState.ARCHIVED,
                sa.or_(
                    table.refresh_due_at <= now,
                    sa.and_(
                        sa.or_(
                            table.archive_status.is_(None),
                            table.archive_status.not_in(FINAL_ARCHIVE_STATUSES),
                        ),
                        table.updated_at <= now - REFRESH_MIN_AGE,
                    ),
                ),
                table.id.not_in(exclude) if exclude else sa.true(),
            )
            .order_by(table.updated_at, table.seq)
            .limit(1)
            .with_for_update(skip_locked=True, of=table)
        )
        due.extend(session.scalars(stmt))
    return min(due, key=lambda row: row.updated_at, default=None)


def _reread(session: Session, table: type[Row], row_id: uuid.UUID) -> Row:
    stmt = sa.select(table).where(table.id == row_id).with_for_update().execution_options(populate_existing=True)
    return session.scalars(stmt).one()


def _apply_archive(row: Row, archive: dict) -> None:
    """Copy what Stash says about the archive onto the row."""
    row.archive_id = str(archive.get("id") or row.archive_id or "")[:64]
    page_url = archive.get("page_url")
    if isinstance(page_url, str) and page_url:
        row.page_url = page_url[:2048]
    status = archive.get("status")
    row.archive_status = status[:32] if isinstance(status, str) else row.archive_status
    # Stash's `problem`: set while a capture has failed, null otherwise (a rerun that works clears it).
    problem = archive.get("problem")
    if isinstance(problem, dict):
        code, hint, message = problem.get("code"), problem.get("hint"), problem.get("message")
        row.problem_code = code[:32] if isinstance(code, str) and code else None
        row.problem_hint = hint[:1000] if isinstance(hint, str) and hint else None
        row.problem_message = message[:2000] if isinstance(message, str) and message else None
    elif "problem" in archive:
        row.problem_code = row.problem_hint = row.problem_message = None
    completed_at = archive.get("completed_at")
    if isinstance(completed_at, str) and completed_at:
        with contextlib.suppress(ValueError):
            row.archive_completed_at = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))


def _retry_after(response: StashResponse) -> timedelta:
    if response.retry_after is None:
        return DEFAULT_RETRY_AFTER
    return timedelta(seconds=response.retry_after)


def _record(row: Row, response: StashResponse, outcome: Outcome, now: datetime) -> None:
    row.last_status = response.status
    row.updated_at = now  # explicit, so the refresh's "untouched since" check runs on the run's clock
    if row.first_attempted_at is None:
        row.first_attempted_at = now
    if outcome is Outcome.RATE_LIMITED:
        # Not the row's fault: wait what Stash asks, and keep the backoff where it was.
        row.last_error = response.error or "rate_limited"
        row.next_attempt_at = now + _retry_after(response)
        return
    row.attempts += 1
    if outcome is Outcome.ARCHIVED:
        assert response.archive is not None
        row.state = StashArchiveState.ARCHIVED
        row.requested_at = now
        row.next_attempt_at = None
        row.last_error = None
        _apply_archive(row, response.archive)
        return
    row.last_error = response.error or (response.body[:500] if response.body else None)
    if outcome is Outcome.FAILED:
        row.state = StashArchiveState.FAILED
        row.next_attempt_at = None
        logger.warning(
            "stash refused to archive %s for project %s: %s %s",
            row.url,
            row.project_id,
            response.status,
            row.last_error,
        )
    else:
        row.next_attempt_at = now + backoff(row.attempts)


def _is_config_error(status: int | None) -> bool:
    """A 4xx other than 404 (the archive is gone), 429 (slow down) and 422 (the URL) points at the setup."""
    return status is not None and 400 <= status < 500 and status not in (404, 422, 429)


def _config_error(response: StashResponse) -> None:
    logger.error(
        "stash answered %s (%s): check KRATER_STASH_URL and the `stash` scope on the Krater app in Weave; "
        "the archive requests wait",
        response.status,
        response.error,
    )


def _follows_stopped(result: DeliveryResult, run: follows.FollowRun, weave_client: WeaveClient) -> bool:
    """Note why the follow part of the run stopped. Returns whether the whole run stops: a rate limit (per token,
    so the archives would get it too) or a refused token (401). A bare 404 means Stash has no follow API yet: the
    follows wait quietly. Any other 4xx is a configuration error for the follows only: the archives still go."""
    if run.stop is None:
        return False
    if run.stop == follows.RATE_LIMITED:
        result.stopped = "rate_limited"
        return True
    if run.stop == follows.TOKEN:
        weave_client.invalidate_stash_token()
        _config_error(StashResponse(status=run.status))
        result.stopped = f"http_{run.status}"
        return True
    if run.stop == follows.UNAVAILABLE:
        logger.info("stash: the follow API answered 404; the follows wait and the archives go on")
        result.follows_stopped = "unavailable"
        return False
    if run.stop == follows.DOWN:
        # Stash's 5xx or no answer, more than once: the follows wait for the next run, quietly. The archives go on.
        result.follows_stopped = "down"
        return False
    _config_error(StashResponse(status=run.status))
    result.follows_stopped = f"http_{run.status}"
    return False


def deliver(
    session: Session,
    client: StashClient,
    weave_client: WeaveClient,
    *,
    limit: int,
    base_url: str,
    now: Callable[[], datetime] = _utcnow,
) -> DeliveryResult:
    """Ask Stash to archive up to `limit` due rows, committing after each one, then refresh up to `limit`
    unfinished archives. Returns what happened."""
    result = DeliveryResult()
    try:
        token = weave_client.stash_token()
    except WeaveUnavailableError:
        logger.warning("stash: no `stash` token from Weave; the archive requests wait for the next run", exc_info=True)
        result.stopped = "no_token"
        return result

    # The follows get at most half the run's budget, so the archives always get the rest.
    follow_limit = max(limit // 2, 1)
    sent = follows.send(
        session,
        client,
        token,
        limit=follow_limit,
        base_url=base_url,
        patch=PATCH,
        now=now,
        backoff=backoff,
        retry_after=_retry_after,
    )
    result.follows_sent, result.follows_retried = sent.sent, sent.retried
    if _follows_stopped(result, sent, weave_client):
        return result

    for _ in range(max(limit - sent.requests, 0)):
        current = now()
        row = next_row(session, current)
        if row is None:
            session.commit()
            break
        response = client.create_archive(token=token, **archive_request(row, base_url=base_url))
        outcome = classify(response)
        _record(row, response, outcome, current)
        session.commit()

        if outcome is Outcome.ARCHIVED:
            result.archived += 1
        elif outcome is Outcome.FAILED:
            result.failed += 1
        else:
            result.retried += 1
        if outcome is Outcome.RATE_LIMITED:
            # The limit is per token, so the rest of this run would hit it too. The next run carries on.
            logger.info("stash: rate limited; the next run carries on after %s", row.next_attempt_at)
            result.stopped = "rate_limited"
            return result
        if outcome is Outcome.RETRY_CONFIG:
            if response.status == 401:
                weave_client.invalidate_stash_token()
            _config_error(response)
            result.stopped = f"http_{response.status}"
            return result

    stash_events.mark(session, now=now())
    reads = 0
    if result.follows_stopped is None:
        read = follows.refresh(session, client, token, limit=follow_limit, now=now)
        result.follows_refreshed, reads = read.refreshed, read.requests
        if _follows_stopped(result, read, weave_client):
            return result
    _refresh(session, client, token, result, limit=max(limit - reads, 0), weave_client=weave_client, now=now)
    if result.stopped is None:
        _send_results(session, client, token, result, base_url=base_url, weave_client=weave_client, now=now)
    return result


def _send_results(
    session: Session,
    client: StashClient,
    token: str,
    result: DeliveryResult,
    *,
    base_url: str,
    weave_client: WeaveClient,
    now: Callable[[], datetime],
) -> None:
    sent = results.send(
        session, client, token, base_url=base_url, patch=PATCH, now=now, backoff=backoff, retry_after=_retry_after
    )
    result.results_sent, result.results_retried = sent.sent, sent.retried
    if sent.refused:
        result.results_fault = "refused"
    if sent.fault is None:
        return
    if sent.fault.status == 429:
        result.stopped = "rate_limited"
        return
    if sent.fault.status == 401:
        weave_client.invalidate_stash_token()
    _config_error(sent.fault)
    result.results_fault = f"http_{sent.fault.status}"


def _refresh(
    session: Session,
    client: StashClient,
    token: str,
    result: DeliveryResult,
    *,
    limit: int,
    weave_client: WeaveClient,
    now: Callable[[], datetime],
) -> None:
    """Fetch the current status of archives Stash is still working on. A row that doesn't change (Stash still
    running, or a transient error) is skipped for the rest of this run, so one run never loops on it. No lock is held
    while Stash answers: a team can resubmit the link of an archive that an event made due."""
    seen: set = set()
    for _ in range(limit):
        current = now()
        row = next_unfinished(session, seen, now=current)
        if row is None:
            session.commit()
            break
        seen.add(row.id)
        table, row_id, archive_id, due = type(row), row.id, row.archive_id, row.refresh_due_at
        assert archive_id is not None
        session.commit()
        response = client.get_archive(archive_id, token=token)
        row = _reread(session, table, row_id)
        if row.archive_id != archive_id:
            session.commit()  # a resubmission asks Stash again: this answer is about the old archive
            continue
        if response.status in (200, 201) and response.archive is not None:
            before = row.archive_status
            _apply_archive(row, response.archive)
            row.last_status = response.status
            row.last_error = None
            stash_events.settle(row, due, now=current, read=True)
            if row.archive_status != before:
                result.refreshed += 1
        elif (response.status, response.error) == (404, "not_found"):
            # An admin deleted the archive in Stash. Stop asking; the page says the copy is gone, and nothing
            # about why the deleted copy had failed. A 404 without Stash's error is a proxy's or a deploy's.
            row.archive_status = "missing"
            stash_events.settle(row, due, now=current, read=True)
            row.problem_code = row.problem_hint = row.problem_message = None
            row.last_status = response.status
            row.last_error = response.error
            result.refreshed += 1
        elif response.status == 429:
            # Leave the row as it was (not even `updated_at`), and let the next run read the rest.
            session.rollback()
            logger.info("stash: rate limited while reading archives; the next run carries on")
            result.stopped = "rate_limited"
            return
        elif _is_config_error(response.status):
            row.last_status = response.status
            row.last_error = response.error
            stash_events.settle(row, due, now=current, read=False)
            session.commit()
            if response.status == 401:
                weave_client.invalidate_stash_token()
            _config_error(response)
            result.stopped = f"http_{response.status}"
            return
        else:
            row.last_status = response.status
            row.last_error = response.error or (response.body[:500] if response.body else None)
            stash_events.settle(row, due, now=current, read=False)
        # `updated_at` moves on every look, so the next run takes the other rows first, and this one waits
        # `REFRESH_MIN_AGE`.
        row.updated_at = current
        session.commit()


_disabled_logged = False


def run(session: Session, weave_client: WeaveClient, settings: Settings) -> DeliveryResult | None:
    """The worker's entry point. Does nothing (and says so once per process) when `KRATER_STASH_URL` is blank."""
    global _disabled_logged
    if not settings.stash_url:
        if not _disabled_logged:
            logger.info("stash: KRATER_STASH_URL is blank; submission URLs stay in stash_archives until it is set")
            _disabled_logged = True
        return None
    client = StashClient(settings.stash_url, timeout_seconds=settings.stash_timeout_seconds)
    try:
        return deliver(session, client, weave_client, limit=settings.stash_batch_size, base_url=settings.base_url)
    finally:
        client.close()


__all__ = [
    "DeliveryResult",
    "Outcome",
    "archive_request",
    "backoff",
    "classify",
    "deliver",
    "next_row",
    "next_unfinished",
    "run",
]
