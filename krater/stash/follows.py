"""The follow sender: tells Stash what `krater.services.stash_follows` decided (start or renew a follow, or stop it),
one row per transaction, and reads the running follows back now and then, so the project page shows how many
archives each made.

Rules (see `docs/stash-integration.md`, "Following the repository"):

- Each row is taken with `SELECT ... FOR UPDATE SKIP LOCKED`, so two workers never send the same action twice.
- A `renew` is `POST /api/v1/follows`: 201 and 200 mean done, and the row keeps Stash's follow. A `stop` is
  `DELETE /api/v1/follows/{id}`: 200 means done, and so do 403 `not_owner` and 404 `not_found` (there is nothing of
  Krater's left to stop). 5xx and network errors are retried with backoff. 429 waits `Retry-After`, counts no
  attempt and stops the run. 401, 403 and other 4xx are retried too, but they are a configuration error: the run
  stops. 422 and 413 on a `renew` mean Stash won't follow the URL: no retry.
- `krater.stash.sender.deliver` runs this in the same run as the archives, with the same token and request budget.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import StashFollow, StashFollowAction
from krater.stash.client import StashClient, StashResponse

logger = logging.getLogger(__name__)

#: A running follow is read back at most this often: Stash looks at a source every 6 hours.
REFRESH_INTERVAL = timedelta(hours=1)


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


def next_stale(session: Session, exclude: set, *, before: datetime) -> StashFollow | None:
    """Lock and return a running follow with nothing to send that nobody read back since `before`, least recently
    read first."""
    stmt = (
        sa.select(StashFollow)
        .where(
            StashFollow.wanted.is_(True),
            StashFollow.action.is_(None),
            StashFollow.follow_id.is_not(None),
            StashFollow.follow_state == "active",
            sa.or_(StashFollow.refreshed_at.is_(None), StashFollow.refreshed_at <= before),
            StashFollow.id.not_in(exclude) if exclude else sa.true(),
        )
        .order_by(StashFollow.refreshed_at.asc().nulls_first(), StashFollow.seq)
        .limit(1)
        .with_for_update(skip_locked=True, of=StashFollow)
    )
    return session.scalars(stmt).first()


def apply_follow(row: StashFollow, follow: dict) -> None:
    """Copy what Stash says about the follow onto the row."""
    if isinstance(follow.get("id"), str) and follow["id"]:
        row.follow_id = follow["id"][:64]
    state = follow.get("state")
    if isinstance(state, str) and state:
        row.follow_state = state[:32]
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


def _gone(response: StashResponse) -> bool:
    """A `stop` that has nothing left to stop: Stash says the follow isn't Krater's, or isn't there."""
    return (response.status, response.error) in ((403, "not_owner"), (404, "not_found"))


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
) -> tuple[int, int, int | None, str | None]:
    """Send up to `limit` due actions, committing after each. Returns how many were done, how many wait for a
    retry, the HTTP status that should stop the run (`None` when it may go on), and why it stopped."""
    done = retried = 0
    for _ in range(limit):
        current = now()
        row = next_due(session, current)
        if row is None:
            session.commit()
            break
        action = row.action
        if action is StashFollowAction.STOP and row.follow_id is None:
            row.action = None  # nothing Stash knows about to stop
            session.commit()
            continue
        if action is StashFollowAction.RENEW:
            response = client.create_follow(token=token, **follow_request(row, base_url=base_url, patch=patch))
            ok = response.status in (200, 201) and response.follow is not None
        else:
            assert row.follow_id is not None
            response = client.stop_follow(row.follow_id, token=token)
            ok = (response.status == 200 and response.follow is not None) or _gone(response)
        row.last_status = response.status
        row.updated_at = current

        if ok:
            done += 1
            row.action = None
            row.attempts = 0
            row.next_attempt_at = None
            row.last_error = None
            if response.follow is not None:
                apply_follow(row, response.follow)
                row.refreshed_at = current
            elif response.status == 404:
                row.follow_state = "missing"
            else:
                row.last_error = response.error
                logger.warning("stash: follow %s of %s is not Krater's; it ends by itself", row.follow_id, row.url)
            if action is StashFollowAction.RENEW:
                row.requested_at = current
            session.commit()
            continue

        if response.status == 429:
            row.last_error = response.error or "rate_limited"
            row.next_attempt_at = current + retry_after(response)
            session.commit()
            logger.info("stash: rate limited; the next run carries on after %s", row.next_attempt_at)
            return done, retried + 1, None, "rate_limited"

        row.last_error = response.error or (response.body[:500] if response.body else None)
        if action is StashFollowAction.RENEW and response.status in (413, 422):
            # Stash won't follow this URL. Nothing to retry; the page says "Not followable".
            row.action = None
            row.next_attempt_at = None
            session.commit()
            logger.warning("stash refused to follow %s for project %s: %s", row.url, row.project_id, row.last_error)
            continue
        row.attempts += 1
        row.next_attempt_at = current + backoff(row.attempts)
        session.commit()
        retried += 1
        status = response.status
        if status is not None and 400 <= status < 500:
            # 401, 403 and anything else unexpected point at the setup, not at this URL.
            return done, retried, status, f"http_{status}"
    return done, retried, None, None


def refresh(
    session: Session,
    client: StashClient,
    token: str,
    *,
    limit: int,
    now: Callable[[], datetime],
) -> tuple[int, int, int | None, str | None]:
    """Read back up to `limit` running follows not read for `REFRESH_INTERVAL`. Returns how many were read, how
    many changed, the HTTP status that should stop the run (`None` when it may go on), and why it stopped."""
    seen: set = set()
    read = changed = 0
    for _ in range(limit):
        current = now()
        row = next_stale(session, seen, before=current - REFRESH_INTERVAL)
        if row is None:
            session.commit()
            break
        seen.add(row.id)
        read += 1
        assert row.follow_id is not None
        response = client.get_follow(row.follow_id, token=token)
        if response.status == 429:
            session.rollback()
            logger.info("stash: rate limited while reading follows; the next run carries on")
            return read, changed, None, "rate_limited"
        before = (row.follow_state, row.archives_count, row.last_archive_id)
        row.last_status = response.status
        if response.status == 200 and response.follow is not None:
            apply_follow(row, response.follow)
            row.last_error = None
        elif (response.status, response.error) == (404, "not_found"):
            row.follow_state = "missing"  # deleted in Stash; a renewal starts a new one
            row.last_error = response.error
        else:
            row.last_error = response.error or (response.body[:500] if response.body else None)
        if (row.follow_state, row.archives_count, row.last_archive_id) != before:
            changed += 1
        row.refreshed_at = current
        row.updated_at = current
        session.commit()
        status = response.status
        if status is not None and 400 <= status < 500 and (status, response.error) != (404, "not_found"):
            return read, changed, status, f"http_{status}"
    return read, changed, None, None


__all__ = [
    "REFRESH_INTERVAL",
    "apply_follow",
    "follow_request",
    "next_due",
    "next_stale",
    "refresh",
    "send",
]
