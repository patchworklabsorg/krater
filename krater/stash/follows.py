"""The follow sender: tells Stash what `krater.services.stash_follows` decided (start or renew a follow, or stop it),
one row at a time, and reads the running follows back now and then, so the project page shows how many archives
each made.

Rules (see `docs/stash-integration.md`, "Following the repository"):

- The worker claims a row (`SELECT ... FOR UPDATE SKIP LOCKED`, counts the attempt, sets a lease in
  `next_attempt_at`) and commits before it asks Stash, so a member's request that changes the row never waits on
  Stash. After the answer it reads the row again: when `sync` changed the decision meanwhile, the newer decision
  stays and only Stash's facts (the follow's id and state) are copied.
- A `renew` is `POST /api/v1/follows`: 201 and 200 mean done. A `stop` is `DELETE /api/v1/follows/{id}`: 200 means
  done, and so do 403 `not_owner` and 404 `not_found`. A `stop` without a follow id (Krater never heard back from its
  `renew`) looks the follow up by URL first. A stop is never sent for a follow a wanted row of the project holds.
- A `stop` that is done adds one row for a last archive of the URL (`stash_archives.add_last`), which the same run asks
  for: the follow may not have archived the last push yet. A stop that `sync` overruled meanwhile adds none.
- 5xx and network errors are retried with backoff. 429 waits `Retry-After`, counts no attempt and stops the whole
  run (the limit is per token). 401 stops the whole run. A bare 404 (Stash without follows) and other 4xx are
  retried with backoff and stop only the follow part of the run: the archives still go. 422 and 413 on a `renew`
  mean Stash won't follow the URL: no retry.
- Every request counts towards the run's budget (`krater.stash.sender.deliver`).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import StashFollow, StashFollowAction
from krater.services import stash_archives, stash_events
from krater.services.stash_follows import normalized
from krater.stash.client import StashClient, StashResponse

logger = logging.getLogger(__name__)

#: A running follow is read back at most this often: Stash looks at a source every 6 hours.
REFRESH_INTERVAL = timedelta(hours=1)

#: How long a claimed row waits before another run may take it, if the run that claimed it never comes back.
LEASE = timedelta(minutes=5)

#: A 200 or 201 without a follow in it breaks the contract: asked again with backoff this many times, then dropped.
MAX_EMPTY_ANSWERS = 5

#: After this many 5xx or unanswered follow requests in a row, the follow part of a run stops: Stash's follow API is
#: down, and the archives get the rest of the run.
MAX_CONSECUTIVE_FAILURES = 3

#: How many follows `GET /api/v1/follows?url=` answers at most (Stash's limit). A full page may leave Krater's out.
LIST_LIMIT = 50

#: Why the follow part of a run stopped. `rate_limited` and `token` stop the whole run; `down` and `unavailable`
#: raise no alert.
RATE_LIMITED, TOKEN, CONFIG, UNAVAILABLE, DOWN = "rate_limited", "token", "config", "unavailable", "down"

#: The error of a lookup that ran out of the run's budget: the next run carries on, no attempt counted.
_OUT_OF_BUDGET = "out of the run's request budget"
#: The error of a lookup that found no follow of the project left to stop: the stop is done.
_NOTHING_TO_STOP = "no follow of this project to stop"
#: The error of a 200 without a follow in it (a proxy's page, say): it says nothing about the follow.
_NO_FOLLOW = "no follow in Stash's answer"


@dataclass
class FollowRun:
    requests: int = 0  # every HTTP request, for the run's budget
    sent: int = 0  # actions Stash took
    retried: int = 0
    reads: int = 0
    refreshed: int = 0  # follows read back whose state or count changed
    stop: str | None = None
    status: int | None = None  # the HTTP status that stopped it


def follow_request(row: StashFollow, *, base_url: str, patch: str) -> dict:
    """The JSON body for `POST /api/v1/follows`. `reference.project` is the Krater `Project.id`, which keys the
    follow in Stash (one per caller, URL and project), so a renewal finds the same follow. The rest is what an
    archive request names, without a revision: each archive the follow makes carries it, so a search in Stash for
    the project's title, its id or a member's Patchwork ID finds those archives too. No `ends_at`: Krater has no
    program end date, so each call makes the follow last 90 days from then (`krater.services.stash_follows`)."""
    from krater.stash.sender import _team_subs  # the archive request's team rule, shared

    project = row.project
    team = _team_subs(project)
    return {
        "url": row.url,
        "reference": {
            "patch": patch,
            "project": str(project.id),
            "project_title": project.title,
            "source": "repo_url",
            "submitter": project.submitter.weave_sub,
            "team": " ".join(team),
            "project_url": f"{base_url.rstrip('/')}/projects/{project.id}",
        },
    }


def next_due(session: Session, now: datetime) -> StashFollow | None:
    """Lock and return the oldest row with an action that may be sent now, or `None`."""
    stmt = (
        sa.select(StashFollow)
        .where(
            StashFollow.action.is_not(None),
            sa.or_(StashFollow.next_attempt_at.is_(None), StashFollow.next_attempt_at <= now),
        )
        .order_by(StashFollow.seq)
        .limit(1)
        .with_for_update(skip_locked=True, of=StashFollow)
    )
    return session.scalars(stmt).first()


def next_stale(session: Session, exclude: set, *, now: datetime) -> StashFollow | None:
    """Lock and return a follow with nothing to send to read back, least recently read first: a running one that nobody
    read for `REFRESH_INTERVAL`, or one an event from Stash made due."""
    stmt = (
        sa.select(StashFollow)
        .where(
            StashFollow.action.is_(None),
            StashFollow.follow_id.is_not(None),
            sa.or_(
                StashFollow.refresh_due_at <= now,
                sa.and_(
                    StashFollow.wanted.is_(True),
                    StashFollow.follow_state == "active",
                    sa.or_(StashFollow.refreshed_at.is_(None), StashFollow.refreshed_at <= now - REFRESH_INTERVAL),
                ),
            ),
            StashFollow.id.not_in(exclude) if exclude else sa.true(),
        )
        .order_by(StashFollow.refreshed_at.asc().nulls_first(), StashFollow.seq)
        .limit(1)
        .with_for_update(skip_locked=True, of=StashFollow)
    )
    return session.scalars(stmt).first()


def _reread(session: Session, row_id: uuid.UUID) -> StashFollow:
    stmt = (
        sa.select(StashFollow)
        .where(StashFollow.id == row_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return session.scalars(stmt).one()


def apply_follow(row: StashFollow, follow: dict) -> None:
    """Copy what Stash says about the follow onto the row."""
    if isinstance(follow.get("id"), str) and follow["id"]:
        row.follow_id = follow["id"][:64]
    state = follow.get("state")
    if isinstance(state, str) and state:
        row.follow_state = state[:32]
    if "stop_reason" in follow:
        reason = follow["stop_reason"]
        row.stop_reason = reason[:32] if isinstance(reason, str) and reason else None
    count = follow.get("archives_count")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        row.archives_count = count
    last = follow.get("last_archive_id")
    row.last_archive_id = last[:64] if isinstance(last, str) and last else row.last_archive_id
    timeline = follow.get("timeline_url")
    if isinstance(timeline, str) and timeline:
        row.timeline_url = timeline[:2048]
    ends_at = follow.get("ends_at")
    if isinstance(ends_at, str) and ends_at:
        with contextlib.suppress(ValueError):
            row.ends_at = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))


def _follow_in(response: StashResponse) -> dict | None:
    """The follow in an answer, or `None` for one without."""
    return response.follow if response.follow is not None and response.follow.get("id") else None


def _gone(response: StashResponse) -> bool:
    """A `stop` that has nothing left to stop: Stash says the follow isn't Krater's, or isn't there."""
    return (response.status, response.error) in ((403, "not_owner"), (404, "not_found"))


def _kind(response: StashResponse) -> str | None:
    """What an answer that isn't a success means for the run, or `None` when the run may go on."""
    status = response.status
    if status == 429:
        return RATE_LIMITED
    if status == 401:
        return TOKEN
    if status == 404 and response.error is None:
        # No JSON error: the route isn't there. A Stash without follows (or a wrong KRATER_STASH_URL).
        return UNAVAILABLE
    if status is not None and 400 <= status < 500:
        return CONFIG
    return None


def _held_by_wanted(session: Session, row: StashFollow) -> bool:
    """Whether a wanted row of the same project is the same Stash follow: it holds the follow id, or its URL is
    the same once normalized (Stash keys a follow on the normalized URL). Stopping would stop that one."""
    others = session.scalars(
        sa.select(StashFollow).where(
            StashFollow.project_id == row.project_id, StashFollow.wanted.is_(True), StashFollow.id != row.id
        )
    )
    key = normalized(row.url)
    return any(
        (row.follow_id is not None and other.follow_id == row.follow_id) or normalized(other.url) == key
        for other in others
    )


def _stop_by_url(
    client: StashClient, token: str, *, url: str, project_id: str, run: FollowRun, limit: int
) -> StashResponse:
    """Stop the follow Krater asked for but never heard back about: list the URL's follows and delete the active
    ones whose `reference.project` is this project. A 403 `not_owner` is another caller's follow: skip it. Answers
    a 200 with the last follow stopped, or `_NOTHING_TO_STOP`, when done, else the answer that failed."""
    listed = client.list_follows(url, token=token)
    run.requests += 1
    if listed.status != 200:
        return listed
    follows = listed.follow.get("follows") if listed.follow is not None else None
    if not isinstance(follows, list):
        # Not Stash's answer (a proxy's page): an active follow may still run, so the stop is tried again.
        return StashResponse(status=None, error="no list of follows in Stash's answer")
    stopped: dict | None = None
    matched = False
    for follow in follows:
        if not isinstance(follow, dict) or not isinstance(follow.get("id"), str):
            continue
        reference = follow.get("reference")
        if not isinstance(reference, dict) or reference.get("project") != project_id:
            continue
        matched = True
        if follow.get("state") != "active":
            continue
        if run.requests >= limit:
            return StashResponse(status=None, error=_OUT_OF_BUDGET)
        response = client.stop_follow(follow["id"], token=token)
        run.requests += 1
        if response.status == 200:
            stopped = _follow_in(response)
            if stopped is None:
                return response
        elif not _gone(response):
            return response
    if not matched and len(follows) >= LIST_LIMIT:
        logger.warning(
            "stash: %s has %d follows or more and none is project %s's; an older one may be missed",
            url,
            LIST_LIMIT,
            project_id,
        )
    return StashResponse(status=200, follow=stopped, error=None if stopped is not None else _NOTHING_TO_STOP)


def send(
    session: Session,
    client: StashClient,
    token: str,
    *,
    limit: int,
    base_url: str,
    patch: str,
    now: Callable[[], datetime],
    backoff: Callable[[int], timedelta],
    retry_after: Callable[[StashResponse], timedelta],
) -> FollowRun:
    """Send due actions until `limit` requests are made. Returns what happened, and why it stopped early. A row
    that raises is backed off with the error, and the run goes on."""
    run = FollowRun()
    failures = 0
    while run.requests < limit:
        current = now()
        row = next_due(session, current)
        if row is None:
            session.commit()
            break
        row_id = row.id
        try:
            response = _send_one(session, client, token, row, run, current, limit=limit, base_url=base_url, patch=patch)
            if response is None:
                continue
            action_response, action, wanted = response
            outcome, kind = _settle(
                session, row_id, action, wanted, action_response, current, backoff=backoff, retry_after=retry_after
            )
        except Exception as exc:
            session.rollback()
            logger.exception("stash: follow row %s failed; it waits and the run goes on", row_id)
            _back_off(session, row_id, exc, current, backoff=backoff)
            run.retried += 1
            continue
        if outcome == "done":
            run.sent += 1
        elif outcome == "retry":
            run.retried += 1
        if kind is not None:
            run.stop, run.status = kind, action_response.status
            break
        if action_response.error == _OUT_OF_BUDGET:
            break
        failures = failures + 1 if action_response.status is None or action_response.status >= 500 else 0
        if failures >= MAX_CONSECUTIVE_FAILURES:
            logger.info("stash: the follow API failed %d times in a row; the follows wait for the next run", failures)
            run.stop, run.status = DOWN, action_response.status
            break
    return run


def _back_off(
    session: Session, row_id: uuid.UUID, exc: Exception, current: datetime, *, backoff: Callable[[int], timedelta]
) -> None:
    """Put a row that raised aside with the error, so the run goes on and a later one tries it again."""
    row = _reread(session, row_id)
    row.attempts += 1
    row.next_attempt_at = current + backoff(row.attempts)
    row.last_error = f"{type(exc).__name__}: {exc}"[:500]
    row.updated_at = current
    session.commit()


def _send_one(
    session: Session,
    client: StashClient,
    token: str,
    row: StashFollow,
    run: FollowRun,
    current: datetime,
    *,
    limit: int,
    base_url: str,
    patch: str,
) -> tuple[StashResponse, StashFollowAction, bool] | None:
    """Claim the row and send its action. `None` when there was nothing to send."""
    action, wanted = row.action, row.wanted
    assert action is not None
    if action is StashFollowAction.STOP and _held_by_wanted(session, row):
        row.action, row.attempts, row.next_attempt_at = None, 0, None
        session.commit()
        return None
    # Claim it, and let go of the lock before asking Stash.
    follow_id, url, project_id = row.follow_id, row.url, str(row.project_id)
    body = follow_request(row, base_url=base_url, patch=patch) if action is StashFollowAction.RENEW else None
    row.attempts += 1
    row.next_attempt_at = current + LEASE
    row.updated_at = current
    session.commit()

    if body is not None:
        response = client.create_follow(token=token, **body)
        run.requests += 1
    elif follow_id is not None:
        response = client.stop_follow(follow_id, token=token)
        run.requests += 1
    else:
        response = _stop_by_url(client, token, url=url, project_id=project_id, run=run, limit=limit)
    return response, action, wanted


def _settle(
    session: Session,
    row_id: uuid.UUID,
    action: StashFollowAction,
    wanted: bool,
    response: StashResponse,
    current: datetime,
    *,
    backoff: Callable[[int], timedelta],
    retry_after: Callable[[StashResponse], timedelta],
) -> tuple[str, str | None]:
    """Write Stash's answer on the row, read fresh. Returns `done`, `refused` or `retry`, and what stops the run."""
    row = _reread(session, row_id)
    if response.error == _OUT_OF_BUDGET:
        # Not an answer from Stash: the next run carries on, and the attempt doesn't count.
        row.attempts = max(row.attempts - 1, 0)
        row.next_attempt_at = None
        session.commit()
        return "retry", None
    row.updated_at = current
    body = _follow_in(response)
    empty = response.status in (200, 201) and body is None and action is StashFollowAction.RENEW
    if empty:
        row.empty_answers += 1
    else:
        row.empty_answers = 0
    row.last_status = response.status
    if action is StashFollowAction.RENEW:
        ok = response.status in (200, 201) and body is not None
    else:
        ok = (response.status == 200 and body is not None) or response.error == _NOTHING_TO_STOP or _gone(response)
    kind = None if ok or response.status in (413, 422) else _kind(response)

    if (row.action, row.wanted) != (action, wanted):
        # `sync` decided again while Stash answered: its decision stays. Keep Stash's facts, and make sure a follow
        # Stash just confirmed for a row nobody wants any more gets stopped.
        if body is not None:
            apply_follow(row, body)
            row.refreshed_at = current
        if not row.wanted and row.action is None and row.follow_id is not None and row.follow_state == "active":
            row.action, row.attempts, row.next_attempt_at = StashFollowAction.STOP, 0, None
        session.commit()
        return ("done" if ok else "retry"), kind

    if ok:
        row.action, row.attempts, row.next_attempt_at, row.last_error = None, 0, None, None
        if body is not None:
            apply_follow(row, body)
            row.refreshed_at = current
        elif response.status == 404:
            row.follow_state = "missing"
        elif response.status == 403:
            row.follow_state = "stopped"  # not Krater's to stop, and Krater no longer follows it
            row.last_error = response.error
            logger.warning("stash: follow %s of %s is not Krater's; it ends by itself", row.follow_id, row.url)
        if action is StashFollowAction.RENEW:
            row.requested_at = current
        else:
            # With the stop, or not at all: a run that dies before this commit sends the stop again, and Stash takes it.
            stash_archives.add_last(session, row)
        session.commit()
        return "done", None

    row.last_error = response.error or (response.body[:500] if response.body else None)
    if action is StashFollowAction.STOP and response.status == 200:
        row.last_error = _NO_FOLLOW
    if action is StashFollowAction.RENEW and response.status in (413, 422):
        # Stash won't follow this URL. Nothing to retry; the page says "Not followable".
        row.action, row.attempts, row.next_attempt_at = None, 0, None
        session.commit()
        logger.warning("stash refused to follow %s for project %s: %s", row.url, row.project_id, row.last_error)
        return "refused", None
    if empty and row.empty_answers >= MAX_EMPTY_ANSWERS:
        # Stash keeps answering without a follow. Stop asking; the page says "Not followed".
        row.action, row.attempts, row.empty_answers, row.next_attempt_at = None, 0, 0, None
        row.last_error = _NO_FOLLOW
        session.commit()
        logger.warning("stash answered %s without a follow for %s; Krater stops asking", response.status, row.url)
        return "retry", None
    if kind == RATE_LIMITED:
        # Not the row's fault: wait what Stash asks, and keep the backoff where it was.
        row.attempts = max(row.attempts - 1, 0)
        row.next_attempt_at = current + retry_after(response)
        logger.info("stash: rate limited; the next run carries on after %s", row.next_attempt_at)
    else:
        row.next_attempt_at = current + backoff(row.attempts)
    session.commit()
    return "retry", kind


def refresh(session: Session, client: StashClient, token: str, *, limit: int, now: Callable[[], datetime]) -> FollowRun:
    """Read back up to `limit` follows (`next_stale`), claiming each before the request.
    Returns how many were read and changed, and why it stopped early."""
    run = FollowRun()
    seen: set = set()
    while run.reads < limit:
        current = now()
        row = next_stale(session, seen, now=current)
        if row is None:
            session.commit()
            break
        seen.add(row.id)
        row_id, follow_id, previous, due = row.id, row.follow_id, row.refreshed_at, row.refresh_due_at
        assert follow_id is not None
        row.refreshed_at = current  # the claim: no other run reads it now
        session.commit()

        response = client.get_follow(follow_id, token=token)
        run.reads += 1
        run.requests += 1
        row = _reread(session, row_id)
        if row.follow_id != follow_id:
            session.commit()  # a renewal replaced the follow meanwhile: this answer is about the old one
            continue
        before = (row.follow_state, row.archives_count, row.last_archive_id)
        kind = None
        if response.status == 200 and response.follow is not None:
            # `last_status` and `last_error` stay those of the last action, so a refused renewal still shows.
            apply_follow(row, response.follow)
            stash_events.settle(row, due, now=current, read=True)
        elif (response.status, response.error) == (404, "not_found"):
            row.follow_state = "missing"  # deleted in Stash; a renewal starts a new one
            stash_events.settle(row, due, now=current, read=True)
        else:
            kind = _kind(response)
            if kind == RATE_LIMITED:
                row.refreshed_at = previous  # not read: the next run reads it
            else:
                stash_events.settle(row, due, now=current, read=False)
        if (row.follow_state, row.archives_count, row.last_archive_id) != before:
            run.refreshed += 1
        session.commit()
        if kind is not None:
            run.stop, run.status = kind, response.status
            if kind == RATE_LIMITED:
                logger.info("stash: rate limited while reading follows; the next run carries on")
            break
    return run


__all__ = [
    "CONFIG",
    "DOWN",
    "LIST_LIMIT",
    "MAX_CONSECUTIVE_FAILURES",
    "LEASE",
    "MAX_EMPTY_ANSWERS",
    "RATE_LIMITED",
    "REFRESH_INTERVAL",
    "TOKEN",
    "UNAVAILABLE",
    "FollowRun",
    "apply_follow",
    "follow_request",
    "next_due",
    "next_stale",
    "refresh",
    "send",
]
