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
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import Project, ProjectStatus, StashArchive, StashFollow, StashFollowAction
from krater.services import stash_follows
from krater.services.actor import Actor
from krater.stash import StashClient
from krater.stash import follows as follows_module
from krater.stash import sender as sender_module
from krater.stash.follows import LEASE, LIST_LIMIT, MAX_EMPTY_ANSWERS, REFRESH_INTERVAL, follow_request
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
        self.post_stop_reason: str | None = None  # Stash keeps a follow stopped at its archive limit
        self.post_body: dict | None = None  # answer every POST with this body instead
        self.during: Callable[[httpx.Request], None] | None = None  # runs while Stash "works" on a request

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.during is not None:
            self.during(request)
        follow_id = request.url.path.rsplit("/", 1)[-1]
        if request.url.path == "/api/v1/archives":
            # The archive API works: a follow problem must not hold it up.
            archive = {"id": "arc_1", "status": "queued", "url": REPO, "page_url": f"{STASH_URL}/archives/1"}
            return httpx.Response(201, json=archive)
        if request.method == "GET" and follow_id == "follows":
            return httpx.Response(200, json={"follows": list(self.follows.values())})
        if request.method == "POST":
            status, error = self.post_answer
            if status is None:
                raise httpx.ConnectError("no route")
            if error is not None or status >= 300:
                return httpx.Response(status, json={"error": error} if error else None)
            if self.post_body is not None:
                return httpx.Response(status, json=self.post_body)
            body = self.follows.setdefault("fol_1", follow_body("fol_1"))
            if self.post_stop_reason is not None:
                body["state"], body["stop_reason"] = "stopped", self.post_stop_reason
            else:
                body["state"], body["stop_reason"] = "active", None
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


@pytest.mark.parametrize("status", [200])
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


@pytest.mark.parametrize(("status", "error"), [(503, "weave_unavailable"), (None, None)])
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

    if status == 401:
        assert (result.stopped, result.follows_stopped) == ("http_401", None)
    else:
        # A follow setup problem stops only the follows: the archives still go.
        assert (result.stopped, result.follows_stopped) == (None, "http_403")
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


@pytest.mark.parametrize(("status", "error", "state"), [(403, "not_owner", "stopped"), (404, "not_found", "missing")])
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


def test_a_bare_404_on_a_stop_waits_quietly(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))
    stash.delete_answer = (404, None)  # no JSON error: not Stash's not_found

    result = _deliver(db_session, client, weave_stub)

    assert (result.stopped, result.follows_stopped) == (None, "unavailable")
    assert (row.action, row.attempts) == (StashFollowAction.STOP, 1)


@pytest.mark.parametrize("found_by", ["id", "url"])
def test_a_200_without_a_follow_does_not_end_a_stop(
    db_session: Session,
    stash: FakeStash,
    client: StashClient,
    weave_stub: StubWeaveClient,
    add_follow,
    monkeypatch,
    found_by: str,
) -> None:
    fields = _active() if found_by == "id" else {}
    row = add_follow(**{**fields, "wanted": False, "action": StashFollowAction.STOP})
    stash.follows["fol_1"] = {**follow_body("fol_1"), "reference": {"project": str(row.project_id)}}
    stop_follow = client.stop_follow
    proxy_page = StashClient._parse(httpx.Response(200, text="<html>Sign in</html>"), follow=True)
    monkeypatch.setattr(client, "stop_follow", lambda follow_id, *, token: proxy_page)

    result = _deliver(db_session, client, weave_stub)

    assert (result.follows_sent, result.follows_retried) == (0, 1)
    assert (row.action, row.attempts, row.last_error) == (StashFollowAction.STOP, 1, "no follow in Stash's answer")
    assert row.next_attempt_at is not None and stash.of("POST") == []  # no last archive while it may still run

    monkeypatch.setattr(client, "stop_follow", stop_follow)
    row.next_attempt_at = None
    db_session.flush()
    assert _deliver(db_session, client, weave_stub).follows_sent == 1
    assert (row.action, row.follow_state, row.last_error) == (None, "stopped", None)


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


# --------------------------------------------------------------------------------------------------
# A follow problem never holds up the archives; the budget counts every request
# --------------------------------------------------------------------------------------------------


def _archive_row(db_session: Session, row: StashFollow) -> StashArchive:
    archive = StashArchive(project_id=row.project_id, url=REPO, source="repo_url")
    db_session.add(archive)
    db_session.flush()
    return archive


@pytest.mark.parametrize(
    ("answer", "stopped"), [((404, None), "unavailable"), ((403, "insufficient_scope"), "http_403")]
)
def test_the_archives_go_when_the_follows_cannot(
    db_session: Session,
    stash: FakeStash,
    client: StashClient,
    weave_stub: StubWeaveClient,
    add_follow,
    answer,
    stopped,
) -> None:
    row = add_follow()
    archive = _archive_row(db_session, row)
    stash.post_answer = answer  # a bare 404: a Stash that has no follow API yet

    result = _deliver(db_session, client, weave_stub)

    assert (result.stopped, result.follows_stopped, result.archived) == (None, stopped, 1)
    assert archive.archive_id is not None
    assert (row.action, row.attempts, row.next_attempt_at) == (
        StashFollowAction.RENEW,
        1,
        NOW + timedelta(seconds=30),
    )


def test_a_refused_follow_request_counts_towards_the_budget(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    _archive_row(db_session, row)
    stash.post_answer = (422, "invalid")

    result = _deliver(db_session, client, weave_stub, limit=1)

    assert result.archived == 0
    assert [r.url.path for r in stash.requests] == ["/api/v1/follows"]


def test_a_success_without_a_follow_is_retried_then_given_up(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    stash.post_body = {"ok": True}  # not the contract

    at = NOW
    for _ in range(MAX_EMPTY_ANSWERS):
        assert row.action is StashFollowAction.RENEW
        _deliver(db_session, client, weave_stub, at=at)
        at += timedelta(hours=2)

    assert len(stash.of("POST")) == MAX_EMPTY_ANSWERS
    assert (row.action, row.follow_id) == (None, None)
    shown = stash_follows.display(row)
    assert shown is not None and shown.label == "Not followed"


# --------------------------------------------------------------------------------------------------
# The row is free while Stash answers; a newer decision wins
# --------------------------------------------------------------------------------------------------


def test_the_claim_is_committed_before_stash_is_asked(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    seen: list[tuple] = []

    def during(request: httpx.Request) -> None:
        # The worker's transaction is over while Stash works: the row is free, with the claim on it.
        fresh = db_session.scalars(
            sa.select(StashFollow).where(StashFollow.id == row.id).execution_options(populate_existing=True)
        ).one()
        seen.append((fresh.attempts, fresh.next_attempt_at))

    stash.during = during

    _deliver(db_session, client, weave_stub)

    assert seen == [(1, NOW + LEASE)]
    assert row.action is None


def test_a_withdrawal_while_the_start_is_on_its_way_stops_the_new_follow(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    project = db_session.get(Project, row.project_id)
    assert project is not None

    def during(request: httpx.Request) -> None:
        if request.method == "POST":
            project.status = ProjectStatus.WITHDRAWN
            stash_follows.sync(db_session, project)
            db_session.commit()

    stash.during = during

    _deliver(db_session, client, weave_stub)

    # The start's answer came back for a row nobody wants: Krater keeps the id and stops it, in the same run.
    assert (row.follow_id, row.wanted) == ("fol_1", False)
    assert [(r.method, r.url.path.rsplit("/", 1)[-1]) for r in stash.requests] == [
        ("POST", "follows"),
        ("DELETE", "fol_1"),
        ("POST", "archives"),  # the last archive (tests/stash/test_last_archives.py)
    ]
    assert (row.action, row.follow_state) == (None, "stopped")


def test_a_renewal_while_the_stop_is_on_its_way_keeps_the_renewal(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))
    project = db_session.get(Project, row.project_id)
    assert project is not None

    def during(request: httpx.Request) -> None:
        if request.method == "DELETE":
            stash_follows.sync(db_session, project, renew=True)
            db_session.commit()

    stash.during = during

    _deliver(db_session, client, weave_stub, limit=1)

    assert (row.wanted, row.action, row.follow_state) == (True, StashFollowAction.RENEW, "stopped")


# --------------------------------------------------------------------------------------------------
# Never stop a follow a wanted row holds; find a follow Krater never heard back about
# --------------------------------------------------------------------------------------------------


def test_a_stop_is_not_sent_for_a_follow_a_wanted_row_holds(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    old = add_follow(**_active(wanted=False, action=StashFollowAction.STOP))
    db_session.add(
        StashFollow(project_id=old.project_id, url=f"{REPO}-2", wanted=True, follow_id="fol_1", follow_state="active")
    )
    db_session.flush()

    result = _deliver(db_session, client, weave_stub)

    assert stash.of("DELETE") == []
    assert (old.action, result.follows_sent) == (None, 0)


def test_a_stop_without_a_follow_id_finds_kraters_follow_by_url(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(wanted=False, action=StashFollowAction.STOP)
    project_id = str(row.project_id)
    stash.follows["fol_1"] = {**follow_body("fol_1"), "reference": {"project": project_id}}
    stash.follows["fol_2"] = {**follow_body("fol_2"), "reference": {"project": "another"}}
    stash.follows["fol_3"] = {**follow_body("fol_3"), "reference": {"project": project_id}, "state": "ended"}

    result = _deliver(db_session, client, weave_stub)

    [listed] = stash.of("GET")
    assert listed.url.params["url"] == REPO
    assert [str(r.url) for r in stash.of("DELETE")] == [f"{STASH_URL}/api/v1/follows/fol_1"]
    assert result.follows_sent == 1
    assert (row.action, row.follow_id, row.follow_state) == (None, "fol_1", "stopped")


def test_a_lookup_skips_a_follow_that_is_not_kraters(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(wanted=False, action=StashFollowAction.STOP)
    stash.follows["fol_1"] = {**follow_body("fol_1"), "reference": {"project": str(row.project_id)}}
    stash.delete_answer = (403, "not_owner")

    result = _deliver(db_session, client, weave_stub)

    assert (result.follows_sent, row.action, row.follow_id) == (1, None, None)


def test_a_lookup_answered_without_a_list_of_follows_is_tried_again(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow, monkeypatch
) -> None:
    row = add_follow(wanted=False, action=StashFollowAction.STOP)
    stash.follows["fol_1"] = {**follow_body("fol_1"), "reference": {"project": str(row.project_id)}}
    proxy_page = StashClient._parse(httpx.Response(200, text="<html>Sign in</html>"), follow=True)
    monkeypatch.setattr(client, "list_follows", lambda url, *, token: proxy_page)

    result = _deliver(db_session, client, weave_stub)

    assert (result.follows_sent, result.follows_retried) == (0, 1)
    assert (row.wanted, row.action, row.attempts) == (False, StashFollowAction.STOP, 1)
    assert row.next_attempt_at is not None and row.last_error == "no list of follows in Stash's answer"
    assert stash.of("POST") == []  # no last archive for a follow that may still run


# --------------------------------------------------------------------------------------------------
# The archive limit
# --------------------------------------------------------------------------------------------------


def test_a_renewal_answered_with_a_follow_at_its_archive_limit_keeps_the_reason(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    stash.post_stop_reason = "archive_limit"

    _deliver(db_session, client, weave_stub)

    assert (row.action, row.follow_state, row.stop_reason) == (None, "stopped", "archive_limit")
    shown = stash_follows.display(row)
    assert shown is not None and shown.label == "Archive limit reached"


# --------------------------------------------------------------------------------------------------
# Round 2: half the budget, a run that stops when Stash's follow API is down, a poison row, the lookup's budget
# --------------------------------------------------------------------------------------------------


def _more_follows(db_session: Session, member: Actor, count: int) -> list[StashFollow]:
    rows = []
    for n in range(count):
        project = new_project(db_session, member, title=f"Rover {n}", write_up="A rover.", repo_url=f"{REPO}-{n}")
        project.current_revision.submitted_at = NOW - timedelta(days=1)
        project.status = ProjectStatus.APPROVED
        stash_follows.sync(db_session, project)
        rows.extend(stash_follows.for_project(db_session, project))
    db_session.flush()
    return rows


def test_follow_errors_stop_after_three_in_a_row_and_the_archives_go(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow, member
) -> None:
    row = add_follow()
    _more_follows(db_session, member, 4)
    archive = _archive_row(db_session, row)
    stash.post_answer = (500, None)

    result = _deliver(db_session, client, weave_stub)

    assert len(stash.of("POST")) == 3 + 1  # three follows, then the archive
    assert (result.stopped, result.follows_stopped, result.follows_retried) == (None, "down", 3)
    assert archive.archive_id is not None


def test_follows_take_at_most_half_the_budget(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow, member
) -> None:
    row = add_follow()
    _more_follows(db_session, member, 3)
    archive = _archive_row(db_session, row)

    result = _deliver(db_session, client, weave_stub, limit=4)

    assert result.follows_sent == 2
    assert archive.archive_id is not None


def test_a_row_that_raises_is_set_aside_and_the_run_goes_on(
    db_session: Session,
    stash: FakeStash,
    client: StashClient,
    weave_stub: StubWeaveClient,
    add_follow,
    monkeypatch,
) -> None:
    row = add_follow()
    archive = _archive_row(db_session, row)

    def broken(*args, **kwargs):
        raise ValueError("a broken project")

    monkeypatch.setattr(follows_module, "follow_request", broken)
    db_session.commit()  # in production every row the run reads is committed; the rollback keeps them

    result = _deliver(db_session, client, weave_stub)

    db_session.refresh(row)
    assert row.action is StashFollowAction.RENEW
    assert row.next_attempt_at == NOW + timedelta(seconds=30)
    assert row.last_error == "ValueError: a broken project"
    assert (result.stopped, result.archived) == (None, 1)
    assert archive.archive_id is not None


def test_empty_answers_count_only_in_a_row(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow()
    at = NOW
    for answer in [(200, None)] * (MAX_EMPTY_ANSWERS - 1) + [(500, None)] + [(200, None)]:
        if answer[0] == 200:
            stash.post_answer, stash.post_body = (200, None), {"ok": True}
        else:
            stash.post_answer, stash.post_body = answer, None
        _deliver(db_session, client, weave_stub, at=at)
        at += timedelta(hours=2)

    assert (row.action, row.empty_answers) == (StashFollowAction.RENEW, 1)


def test_a_lookup_stops_at_the_budget_and_the_next_run_carries_on(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow
) -> None:
    row = add_follow(wanted=False, action=StashFollowAction.STOP)
    project_id = str(row.project_id)
    for n in (1, 2):
        stash.follows[f"fol_{n}"] = {**follow_body(f"fol_{n}"), "reference": {"project": project_id}}

    _deliver(db_session, client, weave_stub, limit=4)  # the follows get 2 requests: the list and one stop

    assert len(stash.of("DELETE")) == 1
    assert (row.action, row.attempts, row.next_attempt_at) == (StashFollowAction.STOP, 0, None)


def test_a_full_list_without_kraters_follow_is_logged(
    db_session: Session, stash: FakeStash, client: StashClient, weave_stub: StubWeaveClient, add_follow, caplog
) -> None:
    row = add_follow(wanted=False, action=StashFollowAction.STOP)
    for n in range(LIST_LIMIT):
        stash.follows[f"fol_{n}"] = {**follow_body(f"fol_{n}"), "reference": {"project": "another"}}

    _deliver(db_session, client, weave_stub)

    assert row.action is None
    assert "an older one may be missed" in caplog.text
