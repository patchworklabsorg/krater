"""What an event from Stash makes the worker do (`krater.services.stash_events` and the read-backs of
`krater.stash.sender` and `krater.stash.follows`): read the archive or follow it names again, and believe only that."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    ProjectStatus,
    ProjectUpdate,
    StashArchive,
    StashArchiveState,
    StashEvent,
    StashFollow,
    StashFollowAction,
    StashLastArchive,
    StashOutputArchive,
)
from krater.services import stash_archives, stash_events
from krater.services.actor import Actor
from krater.stash import StashClient
from krater.stash.sender import DeliveryResult, deliver
from krater.weave import StubWeaveClient
from tests.factories import new_project

STASH_URL = "https://stash.test"
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
REPO = "https://github.com/someone/rover"


class FakeStash:
    """Answers each `GET` from `answers`, by id: a status and a body. Anything else is a 404."""

    def __init__(self) -> None:
        self.answers: dict[str, tuple[int, dict]] = {}
        self.read: list[str] = []
        self.during: Callable[[], None] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", request
        item = request.url.path.rsplit("/", 1)[-1]
        self.read.append(item)
        if self.during is not None:
            self.during()
        status, body = self.answers.get(item, (404, {"error": "not_found"}))
        return httpx.Response(status, json={"id": item, **body})


@pytest.fixture(autouse=True)
def _logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alembic's `fileConfig` (run by the `engine` fixture) disables loggers that already exist."""
    monkeypatch.setattr(stash_events.logger, "disabled", False)


@pytest.fixture
def stash() -> FakeStash:
    return FakeStash()


@pytest.fixture
def run(db_session: Session, stash: FakeStash, weave_stub: StubWeaveClient) -> Callable[..., DeliveryResult]:
    client = StashClient(STASH_URL, http_client=httpx.Client(transport=httpx.MockTransport(stash.handler)))

    def _run(at: datetime = NOW) -> DeliveryResult:
        return deliver(db_session, client, weave_stub, limit=30, base_url="https://krater.test", now=lambda: at)

    return _run


@pytest.fixture
def project(db_session: Session, member: Actor):
    project = new_project(db_session, member, title="Rover", write_up="A rover.", repo_url=REPO)
    project.status = ProjectStatus.APPROVED
    db_session.flush()
    return project


@pytest.fixture
def archive(db_session: Session, project) -> StashArchive:
    """An archive Stash finished, that Krater read just now: no poll reads it again."""
    row = StashArchive(
        project_id=project.id,
        url=REPO,
        source="repo_url",
        state=StashArchiveState.ARCHIVED,
        archive_id="arc_1",
        archive_status="partial",
        problem_code="not_public",
        updated_at=NOW,
    )
    db_session.add(row)
    db_session.flush()
    return row


@pytest.fixture
def follow(db_session: Session, project) -> StashFollow:
    """A running follow that Krater read just now: no poll reads it for an hour."""
    row = StashFollow(project_id=project.id, url=REPO, follow_id="fol_1", follow_state="active", refreshed_at=NOW)
    db_session.add(row)
    db_session.flush()
    return row


def _event(db_session: Session, kind: str, *, event_id: str = "evt_1", **data) -> None:
    assert stash_events.record(db_session, {"id": event_id, "type": kind, "data": data})
    db_session.commit()


def _waiting(db_session: Session) -> int:
    return db_session.scalar(sa.select(sa.func.count()).where(StashEvent.handled_at.is_(None)))


def test_without_an_event_nothing_is_read_early(run, stash: FakeStash, archive, follow) -> None:
    run()
    assert stash.read == []


def test_a_finished_archive_is_read_again_and_stash_is_believed_not_the_event(
    db_session: Session, run, stash: FakeStash, archive: StashArchive
) -> None:
    # Someone ran the archive again in Stash. The event says `failed`; the archive is `done` by now.
    stash.answers["arc_1"] = (200, {"status": "done", "problem": None, "completed_at": "2026-12-22T11:59:00Z"})
    _event(db_session, "archive.finished", archive="arc_1", status="failed", problem="blocked", follow=None)

    result = run()

    assert stash.read == ["arc_1"]
    assert (archive.archive_status, archive.problem_code, archive.refresh_due_at) == ("done", None, None)
    assert (result.refreshed, _waiting(db_session)) == (1, 0)
    run(NOW + timedelta(minutes=5))
    assert stash.read == ["arc_1"]


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        ("follow.archived", {"archive": "arc_9"}),
        ("archive.finished", {"archive": "arc_9", "status": "done"}),
        ("follow.history_rewritten", {"archive": "arc_9"}),
    ],
)
def test_an_event_of_a_follows_archive_reads_the_follow(
    db_session: Session, run, stash: FakeStash, follow: StashFollow, kind: str, data: dict
) -> None:
    stash.answers["fol_1"] = (200, {"state": "active", "archives_count": 3, "last_archive_id": "arc_9"})
    _event(db_session, kind, follow="fol_1", **data)

    run()

    assert stash.read == ["fol_1"]
    assert (follow.archives_count, follow.last_archive_id, follow.refresh_due_at) == (3, "arc_9", None)


def test_a_stopped_follow_shows_as_stopped(db_session: Session, run, stash: FakeStash, follow: StashFollow) -> None:
    stash.answers["fol_1"] = (200, {"state": "stopped", "stop_reason": "archive_limit", "archives_count": 100})
    _event(db_session, "follow.stopped", follow="fol_1", state="stopped", stop_reason="archive_limit")

    run()

    assert (follow.follow_state, follow.stop_reason, follow.archives_count) == ("stopped", "archive_limit", 100)


def test_every_row_with_the_id_is_read(
    db_session: Session, run, stash: FakeStash, project, archive: StashArchive
) -> None:
    # Two links Stash takes for one URL: the second request answered with the first archive.
    twin = StashArchive(
        project_id=project.id,
        url=f"{REPO}/",
        source="links",
        state=StashArchiveState.ARCHIVED,
        archive_id="arc_1",
        archive_status="partial",
        updated_at=NOW,
    )
    db_session.add(twin)
    db_session.flush()
    stash.answers["arc_1"] = (200, {"status": "done", "problem": None})
    _event(db_session, "archive.finished", archive="arc_1")

    run()

    assert (archive.archive_status, twin.archive_status) == ("done", "done")


def test_an_unknown_archive_and_follow_are_a_log_line(
    db_session: Session, run, stash: FakeStash, archive, follow, caplog: pytest.LogCaptureFixture
) -> None:
    _event(db_session, "archive.finished", archive="arc_7", follow="fol_7")

    with caplog.at_level(logging.INFO):
        run()

    assert (stash.read, _waiting(db_session)) == ([], 0)
    assert "names nothing Krater knows: archive arc_7, follow fol_7" in caplog.text


@pytest.mark.parametrize(("status", "wait"), [(429, timedelta(seconds=5)), (500, stash_events.RETRY_AFTER)])
def test_a_read_that_fails_is_tried_again_later(
    db_session: Session,
    run,
    stash: FakeStash,
    archive: StashArchive,
    follow: StashFollow,
    status: int,
    wait: timedelta,
) -> None:
    stash.answers |= {"arc_1": (status, {"error": "no"}), "fol_1": (status, {"error": "no"})}
    _event(db_session, "archive.finished", archive="arc_1", follow="fol_1")
    run()
    assert archive.archive_status == "partial"

    stash.answers = {"arc_1": (200, {"status": "done"}), "fol_1": (200, {"state": "active", "archives_count": 1})}
    stash.read.clear()
    if status == 500:
        run(NOW + wait - timedelta(seconds=1))
        assert stash.read == []
    run(NOW + wait)
    assert (archive.archive_status, archive.refresh_due_at) == ("done", None)
    assert (follow.archives_count, follow.refresh_due_at) == (1, None)


def test_a_404_that_is_not_stashs_own_does_not_mark_a_good_archive_as_deleted(
    db_session: Session, run, stash: FakeStash, archive: StashArchive
) -> None:
    stash.answers["arc_1"] = (404, {})  # a proxy, while Stash restarts
    _event(db_session, "archive.finished", archive="arc_1")
    run()
    assert (archive.archive_status, archive.refresh_due_at) == ("partial", NOW + stash_events.RETRY_AFTER)

    stash.answers.clear()
    run(NOW + stash_events.RETRY_AFTER)
    assert (archive.archive_status, archive.refresh_due_at) == ("missing", None)


def test_a_resubmission_during_the_read_keeps_its_new_request(
    db_session: Session, run, stash: FakeStash, project, archive: StashArchive
) -> None:
    stash.answers["arc_1"] = (200, {"status": "done", "problem": None})
    _event(db_session, "archive.finished", archive="arc_1")

    def the_team_resubmits() -> None:
        stash_archives._reset_for_new_request(archive, project.current_revision)
        db_session.commit()

    stash.during = the_team_resubmits

    run()

    assert (archive.state, archive.archive_id, archive.archive_status) == (StashArchiveState.PENDING, None, None)
    assert archive.refresh_due_at is None


def test_an_event_during_a_follow_read_is_not_lost(
    db_session: Session, run, stash: FakeStash, follow: StashFollow
) -> None:
    stash.answers["fol_1"] = (200, {"state": "active", "archives_count": 1})
    _event(db_session, "follow.archived", follow="fol_1")

    def another_run_marks_the_next_event() -> None:
        stash.during = None
        _event(db_session, "follow.stopped", event_id="evt_2", follow="fol_1")
        stash_events.mark(db_session, now=NOW + timedelta(seconds=1))

    stash.during = another_run_marks_the_next_event
    run()
    assert (follow.archives_count, follow.refresh_due_at) == (1, NOW + timedelta(seconds=1))

    stash.answers["fol_1"] = (200, {"state": "ended", "stop_reason": "ended"})
    run(NOW + timedelta(seconds=5))
    assert (follow.follow_state, follow.refresh_due_at) == ("ended", None)


def test_a_follow_with_something_to_send_waits_for_that(
    db_session: Session, run, stash: FakeStash, follow: StashFollow
) -> None:
    follow.action, follow.next_attempt_at = StashFollowAction.RENEW, NOW + timedelta(minutes=30)
    db_session.flush()
    _event(db_session, "follow.stopped", follow="fol_1")

    run()

    db_session.refresh(follow)
    assert (stash.read, follow.refresh_due_at) == ([], NOW)


def test_old_handled_events_are_dropped_and_waiting_ones_stay(db_session: Session) -> None:
    db_session.add_all(
        [
            StashEvent(id="evt_old", type="follow.stopped", handled_at=NOW - timedelta(days=8)),
            StashEvent(id="evt_new", type="follow.stopped", handled_at=NOW - timedelta(days=6)),
            StashEvent(id="evt_waiting", type="follow.stopped", received_at=NOW - timedelta(days=30)),
        ]
    )
    db_session.flush()

    stash_events.mark(db_session, now=NOW)

    assert set(db_session.scalars(sa.select(StashEvent.id))) == {"evt_new", "evt_waiting"}
    assert _waiting(db_session) == 0


def test_an_event_reads_the_last_archive_of_a_stopped_follow(
    db_session: Session, stash: FakeStash, run: Callable[..., DeliveryResult], project
) -> None:
    last = StashLastArchive(
        project_id=project.id,
        url=REPO,
        state=StashArchiveState.ARCHIVED,
        archive_id="arc_last",
        archive_status="done",
        updated_at=NOW,
    )
    db_session.add(last)
    stash_events.record(
        db_session, {"id": "evt_last", "type": "archive.finished", "data": {"archive": "arc_last", "follow": None}}
    )
    db_session.commit()
    stash.answers["arc_last"] = (200, {"status": "partial"})

    run()

    assert stash.read == ["arc_last"]
    assert (last.archive_status, last.refresh_due_at) == ("partial", None)


def test_an_event_reads_the_archive_of_published_work(
    db_session: Session, stash: FakeStash, run: Callable[..., DeliveryResult], project, member: Actor
) -> None:
    update = ProjectUpdate(
        project_id=project.id, author_id=member.user.id, ceiling_cents=0, spent_cents=0, jobs_since=0
    )
    db_session.add(update)
    db_session.flush()
    output = StashOutputArchive(
        project_id=project.id,
        update_id=update.id,
        url=REPO,
        state=StashArchiveState.ARCHIVED,
        archive_id="arc_out",
        archive_status="done",
        updated_at=NOW,
    )
    db_session.add(output)
    _event(db_session, "archive.finished", archive="arc_out", follow=None)
    stash.answers["arc_out"] = (200, {"status": "partial"})

    run()

    assert stash.read == ["arc_out"]
    assert (output.archive_status, output.refresh_due_at) == ("partial", None)
