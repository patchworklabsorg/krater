"""`krater.stash.follows`: the follow requests in the sender's run, against a fake Stash (`httpx.MockTransport`).

Each answer from Stash's contract (`docs/api.md`, "Follow a URL over time"): 201 a new follow, 200 a renewal, 422
a URL Stash won't follow, 503 Weave down, 429, 401/403 the token; on a stop, 403 `not_owner` and 404 `not_found`
as done; the backoff, the shared budget, and the read-back of running follows.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.orm import Session

from krater.models import Project, ProjectStatus, StashArchive, StashFollow, StashFollowAction
from krater.services import stash_follows
from krater.services.actor import Actor
from krater.stash import StashClient
from krater.stash import follows as follows_module
from krater.stash import sender as sender_module
from krater.stash.follows import REFRESH_INTERVAL, follow_request
from krater.stash.sender import deliver
from krater.weave import StubWeaveClient
from krater.weave.stub import STUB_STASH_TOKEN
from tests.factories import new_project

STASH_URL = "https://stash.test"
BASE_URL = "https://krater.test"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
REPO = "https://github.com/someone/rover"
TIMELINE = f"{STASH_URL}/archives/timeline?url=https%3A%2F%2Fgithub.com%2Fsomeone%2Frover"


def follow_body(follow_id: str = "fol_1", *, state: str = "active", archives_count: int = 0) -> dict:
    return {
        "id": follow_id,
        "state": state,
        "url": REPO,
        "normalized_url": REPO,
        "reference": {"project": "x"},
        "ends_at": "2027-03-20T12:00:00Z",
        "stopped_at": None,
        "stop_reason": None,
        "archives_count": archives_count,
        "last_archive_id": f"arc_{archives_count}" if archives_count else None,
        "timeline_url": TIMELINE,
    }


class FakeStash:
    """Answers `POST /follows` with `post_answer` (a status and an optional error) or a follow, `DELETE` with
    `delete_answer` or the stopped follow, and `GET` with `follows[id]` (404 `not_found` without one)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.follows: dict[str, dict] = {}
        self.post_answer: tuple[int | None, str | None] = (201, None)
        self.delete_answer: tuple[int | None, str | None] | None = None
        self.get_answer: tuple[int, str | None] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        follow_id = request.url.path.rsplit("/", 1)[-1]
        if request.method == "POST":
            status, error = self.post_answer
            if status is None:
                raise httpx.ConnectError("no route")
            if error is not None or status >= 300:
                return httpx.Response(status, json={"error": error})
            body = self.follows.setdefault("fol_1", follow_body("fol_1"))
            body["state"] = "active"
            return httpx.Response(status, json=body)
        if request.method == "DELETE":
            if self.delete_answer is not None:
                status, error = self.delete_answer
                if status is None:
                    raise httpx.ConnectError("no route")
                return httpx.Response(status, json={"error": error} if error else {})
            body = self.follows.get(follow_id) or follow_body(follow_id)
            body["state"] = "stopped"
            return httpx.Response(200, json=body)
        if self.get_answer is not None:
            status, error = self.get_answer
            return httpx.Response(status, json={"error": error})
        body = self.follows.get(follow_id)
        if body is None:
            return httpx.Response(404, json={"error": "not_found"})
        return httpx.Response(200, json=body)

    def of(self, method: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method]


@pytest.fixture(autouse=True)
def _logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alembic's `fileConfig` (run by the `engine` fixture) disables loggers that already exist."""
    monkeypatch.setattr(follows_module.logger, "disabled", False)
    monkeypatch.setattr(sender_module.logger, "disabled", False)


@pytest.fixture
def stash() -> FakeStash:
    return FakeStash()


@pytest.fixture
def client(stash: FakeStash) -> StashClient:
    return StashClient(STASH_URL, http_client=httpx.Client(transport=httpx.MockTransport(stash.handler)))


@pytest.fixture
def add_follow(db_session: Session, member: Actor) -> Callable[..., StashFollow]:
    """An approved project with `REPO` as its repository, and the follow row `stash_follows.sync` writes for it."""

    def _add(**fields) -> StashFollow:
        project = new_project(db_session, member, title="Rover", write_up="A rover.", repo_url=REPO)
        project.current_revision.submitted_at = NOW - timedelta(days=1)
        project.status = ProjectStatus.APPROVED
        stash_follows.sync(db_session, project)
        [row] = stash_follows.for_project(db_session, project)
        for name, value in fields.items():
            setattr(row, name, value)
        db_session.flush()
        return row

    return _add


def _active(**fields) -> dict:
    """The fields of a follow Stash has and that Krater has nothing to send about."""
    return {"action": None, "follow_id": "fol_1", "follow_state": "active", "refreshed_at": NOW, **fields}


def _deliver(db_session: Session, client: StashClient, weave: StubWeaveClient, *, at: datetime = NOW, limit=50):
    return deliver(db_session, client, weave, limit=limit, base_url=BASE_URL, now=lambda: at)


# --------------------------------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------------------------------


def test_the_client_posts_a_follow_with_an_end_time_only_when_given_one(stash: FakeStash, client: StashClient) -> None:
    client.create_follow(url=REPO, reference={"project": "p"}, token="tok")
    client.create_follow(url=REPO, reference={"project": "p"}, token="tok", ends_at=datetime(2027, 3, 1, tzinfo=UTC))

    first, second = stash.of("POST")
    assert str(first.url) == f"{STASH_URL}/api/v1/follows"
    assert first.headers["authorization"] == "Bearer tok"
    assert json.loads(first.content) == {"url": REPO, "reference": {"project": "p"}}
    assert json.loads(second.content)["ends_at"] == "2027-03-01T00:00:00Z"


def test_the_client_reads_and_stops_one_follow(stash: FakeStash, client: StashClient) -> None:
    stash.follows["fol_9"] = follow_body("fol_9", archives_count=2)

    read = client.get_follow("fol_9", token="tok")
    stopped = client.stop_follow("fol_9", token="tok")

    assert read.status == 200 and read.follow is not None and read.follow["archives_count"] == 2
    assert read.archive is None
    assert stopped.follow is not None and stopped.follow["state"] == "stopped"
    assert [(r.method, str(r.url)) for r in stash.requests] == [
        ("GET", f"{STASH_URL}/api/v1/follows/fol_9"),
        ("DELETE", f"{STASH_URL}/api/v1/follows/fol_9"),
    ]
    assert client.get_follow("fol_missing", token="tok").status == 404


# --------------------------------------------------------------------------------------------------
# Start and renew
# --------------------------------------------------------------------------------------------------


def test_the_request_keys_the_follow_on_the_project_and_sends_no_end_time(
    db_session: Session, add_follow, member: Actor
) -> None:
    row = add_follow()
    project = db_session.get(Project, row.project_id)
    assert project is not None

    body = follow_request(row, base_url=BASE_URL, patch="ganymede")

    assert body == {
        "url": REPO,
        "reference": {
            "patch": "ganymede",
            "project": str(project.id),
            "project_title": "Rover",
            "source": "repo_url",
            "submitter": member.user.weave_sub,
            "team": member.user.weave_sub,
            "project_url": f"{BASE_URL}/projects/{project.id}",
        },
    }


@pytest.mark.parametrize("status", [201, 200])
def test_a_start_or_renewal_keeps_stashs_follow(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow, status
) -> None:
    row = add_follow()
    stash.post_answer = (status, None)

    result = _deliver(db_session, client, weave_stub)

    assert (result.follows_sent, result.follows_retried, result.stopped) == (1, 0, None)
    assert (row.action, row.follow_id, row.follow_state, row.timeline_url) == (None, "fol_1", "active", TIMELINE)
    assert (row.requested_at, row.refreshed_at, row.last_status, row.attempts) == (NOW, NOW, status, 0)
    assert row.ends_at == datetime(2027, 3, 20, 12, 0, tzinfo=UTC)
    [request] = stash.of("POST")
    assert request.headers["authorization"] == f"Bearer {STUB_STASH_TOKEN}"
    assert json.loads(request.content) == follow_request(row, base_url=BASE_URL, patch="ganymede")


@pytest.mark.parametrize(("status", "error"), [(503, "weave_unavailable"), (500, None), (None, None)])
def test_stash_down_keeps_the_action_with_backoff(
    db_session: Session,
    stash: FakeStash,
    client: StashClient,
    weave_stub: StubWeaveClient,
    add_follow,
    status,
    error,
) -> None:
    row = add_follow()
    stash.post_answer = (status, error)

    result = _deliver(db_session, client, weave_stub)
    assert (result.follows_sent, result.follows_retried, result.stopped) == (0, 1, None)
    assert (row.action, row.attempts, row.last_status) == (StashFollowAction.RENEW, 1, status)
    assert row.next_attempt_at == NOW + timedelta(seconds=30)

    # Not before the backoff; then it goes through.
    _deliver(db_session, client, weave_stub, at=NOW + timedelta(seconds=10))
    assert len(stash.of("POST")) == 1
    stash.post_answer = (201, None)
    _deliver(db_session, client, weave_stub, at=NOW + timedelta(seconds=30))
    assert (row.action, row.follow_id, row.attempts) == (None, "fol_1", 0)


@pytest.mark.parametrize("status", [422, 413])
def test_a_url_stash_wont_follow_is_not_retried(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow, status
) -> None:
    row = add_follow()
    stash.post_answer = (status, "invalid")

    _deliver(db_session, client, weave_stub)
    _deliver(db_session, client, weave_stub, at=NOW + timedelta(hours=2))

    assert len(stash.of("POST")) == 1
    assert (row.action, row.follow_id, row.refused) == (None, None, True)
    shown = stash_follows.display(row)
    assert shown is not None and shown.label == "Not followable"


def test_a_429_waits_and_stops_the_run_before_the_archives(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    archive = StashArchive(project_id=row.project_id, url=REPO, source="repo_url")
    db_session.add(archive)
    db_session.flush()
    stash.post_answer = (429, "rate_limited")

    result = _deliver(db_session, client, weave_stub)

    assert result.stopped == "rate_limited"
    assert (row.action, row.attempts, row.next_attempt_at) == (StashFollowAction.RENEW, 0, NOW + timedelta(minutes=1))
    assert stash.requests and all("/follows" in r.url.path for r in stash.requests)


@pytest.mark.parametrize(("status", "invalidations"), [(401, 1), (403, 0)])
def test_a_token_problem_retries_later_and_stops_the_run(
    db_session: Session,
    stash: FakeStash,
    client: StashClient,
    weave_stub: StubWeaveClient,
    add_follow,
    caplog,
    status,
    invalidations,
) -> None:
    row = add_follow()
    stash.post_answer = (status, "invalid_token")

    result = _deliver(db_session, client, weave_stub)

    assert result.stopped == f"http_{status}"
    assert (row.action, row.attempts) == (StashFollowAction.RENEW, 1)
    assert weave_stub.stash_token_invalidations == invalidations
    assert "check KRATER_STASH_URL" in caplog.text


def test_follows_and_archives_share_the_runs_budget(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    db_session.add(StashArchive(project_id=row.project_id, url=REPO, source="repo_url"))
    db_session.flush()

    result = _deliver(db_session, client, weave_stub, limit=1)

    assert (result.follows_sent, result.archived) == (1, 0)
    assert [r.url.path for r in stash.requests] == ["/api/v1/follows"]


# --------------------------------------------------------------------------------------------------
# Stop
# --------------------------------------------------------------------------------------------------


def test_a_stop_deletes_the_follow(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))

    result = _deliver(db_session, client, weave_stub)

    assert result.follows_sent == 1
    [request] = stash.of("DELETE")
    assert str(request.url) == f"{STASH_URL}/api/v1/follows/fol_1"
    assert (row.action, row.follow_state, row.last_status) == (None, "stopped", 200)
    shown = stash_follows.display(row)
    assert shown is not None and shown.label == "Follow stopped"


@pytest.mark.parametrize(("status", "error", "state"), [(403, "not_owner", "active"), (404, "not_found", "missing")])
def test_a_stop_with_nothing_of_kraters_to_stop_is_done(
    db_session: Session,
    stash: FakeStash,
    client: StashClient,
    weave_stub: StubWeaveClient,
    add_follow,
    status,
    error,
    state,
) -> None:
    row = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))
    stash.delete_answer = (status, error)

    result = _deliver(db_session, client, weave_stub)

    assert (result.follows_sent, result.stopped) == (1, None)
    assert (row.action, row.follow_state, row.last_status, row.attempts) == (None, state, status, 0)


def test_a_bare_404_on_a_stop_is_the_setup_and_is_retried(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))
    stash.delete_answer = (404, None)  # a wrong KRATER_STASH_URL, not Stash's answer

    result = _deliver(db_session, client, weave_stub)

    assert result.stopped == "http_404"
    assert (row.action, row.attempts) == (StashFollowAction.STOP, 1)


def test_a_stop_while_stash_is_down_is_retried(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))
    stash.delete_answer = (None, None)

    result = _deliver(db_session, client, weave_stub)

    assert (result.follows_retried, result.stopped) == (1, None)
    assert (row.action, row.next_attempt_at) == (StashFollowAction.STOP, NOW + timedelta(seconds=30))


# --------------------------------------------------------------------------------------------------
# Read back
# --------------------------------------------------------------------------------------------------


def test_a_running_follow_is_read_back_each_interval(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active())
    stash.follows["fol_1"] = follow_body(archives_count=3)

    _deliver(db_session, client, weave_stub, at=NOW + REFRESH_INTERVAL - timedelta(minutes=1))
    assert stash.of("GET") == []

    later = NOW + REFRESH_INTERVAL
    result = _deliver(db_session, client, weave_stub, at=later)

    assert result.follows_refreshed == 1
    assert (row.archives_count, row.last_archive_id, row.refreshed_at) == (3, "arc_3", later)
    shown = stash_follows.display(row)
    assert shown is not None and (shown.label, shown.archives_count, shown.timeline_url) == ("Followed", 3, TIMELINE)


def test_a_follow_that_ended_in_stash_is_no_longer_read(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active())
    stash.follows["fol_1"] = follow_body(state="ended", archives_count=5)

    _deliver(db_session, client, weave_stub, at=NOW + REFRESH_INTERVAL)
    _deliver(db_session, client, weave_stub, at=NOW + 3 * REFRESH_INTERVAL)

    assert len(stash.of("GET")) == 1
    assert (row.follow_state, row.archives_count) == ("ended", 5)


def test_a_follow_deleted_in_stash_reads_as_missing(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active())

    result = _deliver(db_session, client, weave_stub, at=NOW + REFRESH_INTERVAL)

    assert result.stopped is None
    assert row.follow_state == "missing"


def test_a_429_while_reading_follows_leaves_them_for_the_next_run(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active())
    stash.get_answer = (429, "rate_limited")

    result = _deliver(db_session, client, weave_stub, at=NOW + REFRESH_INTERVAL)

    assert result.stopped == "rate_limited"
    db_session.refresh(row)
    assert row.refreshed_at == NOW
