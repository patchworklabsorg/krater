"""The archive Krater asks Stash for after it stops a follow (`stash_archives.add_last`), against a fake Stash that
holds a repository: each archive keeps the commit the repository was at, and a request with a known `submission` and URL
answers the archive it made before, as Stash's `ArchivesController` does.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.orm import Session

from krater.models import Project, ProjectStatus, StashFollow
from krater.services import project_updates, stash_archives, stash_follows
from krater.services.actor import Actor
from krater.stash import StashClient
from krater.stash.follows import LEASE
from krater.stash.sender import REFRESH_MIN_AGE, deliver, next_unfinished
from krater.weave import StubWeaveClient
from tests.factories import new_project

STASH_URL = "https://stash.test"
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
REPO = "https://github.com/someone/rover"


class Crash(BaseException):
    """The worker's process dies: nothing in Krater catches it."""


class FakeStash:
    def __init__(self) -> None:
        self.head = "first"
        self.archives: dict[tuple[str, str], dict] = {}  # by submission and URL
        self.follow: dict | None = None
        self.refuse_follows = False
        self.requests: list[tuple[str, str]] = []
        #: Runs after Stash did the work and before Krater hears of it.
        self.after: Callable[[httpx.Request], httpx.Response | None] = lambda request: None

    def handler(self, request: httpx.Request) -> httpx.Response:
        kind = request.url.path.split("/")[3]
        self.requests.append((request.method, kind))
        response = self._archive(request) if kind == "archives" else self._follow(request)
        return self.after(request) or response

    def _archive(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            [body] = [a for a in self.archives.values() if a["id"] == request.url.path.rsplit("/", 1)[-1]]
            body["status"] = "done"
            return httpx.Response(200, json=body)
        sent = json.loads(request.content)
        key = (sent["reference"]["submission"], sent["url"])
        known = key in self.archives
        archive_id = f"arc_{len(self.archives) + 1}"
        body = self.archives.setdefault(
            key,
            {
                "id": archive_id,
                "status": "queued",
                "page_url": f"{STASH_URL}/archives/{archive_id}",
                "revision": self.head,
                "reference": sent["reference"],
            },
        )
        return httpx.Response(200 if known else 201, json=body)

    def _follow(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            if self.refuse_follows:
                return httpx.Response(503)
            self.follow = {"id": "fol_1", "state": "active", "stop_reason": None, "archives_count": 0}
            return httpx.Response(201, json=self.follow)
        if request.url.path.endswith("/follows"):
            return httpx.Response(200, json={"follows": [self.follow] if self.follow else []})
        assert self.follow is not None
        if request.method == "DELETE" and self.follow["state"] == "active":
            self.follow.update(state="stopped", stop_reason="requested")
        return httpx.Response(200, json=self.follow)

    def heads(self) -> list[str]:
        """The commit each archive holds, oldest first."""
        return [archive["revision"] for archive in self.archives.values()]


@pytest.fixture
def stash() -> FakeStash:
    return FakeStash()


@pytest.fixture
def run(db_session: Session, stash: FakeStash, weave_stub: StubWeaveClient) -> Callable[[datetime], None]:
    client = StashClient(STASH_URL, http_client=httpx.Client(transport=httpx.MockTransport(stash.handler)))

    def _run(at: datetime) -> None:
        deliver(db_session, client, weave_stub, limit=30, base_url="https://krater.test", now=lambda: at)

    return _run


@pytest.fixture
def project(db_session: Session, member: Actor, run) -> Project:
    """An approved project that Stash archived once, at the commit `first`, and follows."""
    project = new_project(db_session, member, title="Rover", write_up="A rover.", repo_url=REPO)
    project.current_revision.submitted_at = NOW - timedelta(days=1)
    project.status = ProjectStatus.APPROVED
    stash_archives.sync_project(db_session, project)
    stash_follows.sync(db_session, project)
    db_session.commit()
    run(NOW)
    return project


def _set(db_session: Session, project: Project, status: ProjectStatus) -> StashFollow:
    project.status = status
    stash_follows.sync(db_session, project)
    db_session.commit()
    [row] = stash_follows.for_project(db_session, project)
    return row


def test_a_push_just_before_the_stop_is_in_an_archive_the_project_shows(
    db_session: Session, stash: FakeStash, run, project: Project
) -> None:
    assert stash.heads() == ["first"]
    stash.head = "last push"

    _set(db_session, project, ProjectStatus.COMPLETED)
    run(NOW + timedelta(minutes=1))

    assert stash.heads() == ["first", "last push"]
    [submitted], [last] = (
        stash_archives.for_project(db_session, project),
        stash_archives.last_for_project(db_session, project),
    )
    assert submitted.page_url == f"{STASH_URL}/archives/arc_1"  # what was submitted stays on the page
    shown = stash_archives.display(last)
    assert (shown.source, shown.label, shown.page_url) == (
        "Repo, last copy",
        "Archiving",
        f"{STASH_URL}/archives/arc_2",
    )
    [_, sent] = stash.archives.values()
    assert sent["reference"]["project"] == str(project.id)
    assert (sent["reference"]["source"], sent["reference"]["revision"]) == ("repo_url", "")

    run(NOW + timedelta(minutes=1) + REFRESH_MIN_AGE)

    assert stash_archives.display(last).label == "Archived"
    # Later runs and later syncs ask for nothing more.
    _set(db_session, project, ProjectStatus.COMPLETED)
    run(NOW + timedelta(days=1))
    assert len(stash.archives) == 2


def test_a_stop_that_fails_makes_one_archive_once_stash_takes_it(
    db_session: Session, stash: FakeStash, run, project: Project
) -> None:
    follow = _set(db_session, project, ProjectStatus.COMPLETED)
    stash.after = lambda request: httpx.Response(503) if request.method == "DELETE" else None

    at = NOW
    for _ in range(3):
        at += timedelta(hours=1)
        run(at)
    assert follow.attempts == 3
    assert len(stash.archives) == 1  # Stash has not confirmed the stop

    stash.after = lambda request: None
    run(at + timedelta(hours=1))
    run(at + timedelta(hours=2))

    assert len(stash.archives) == 2


def test_a_lost_answer_to_the_last_archive_makes_no_second_one(
    db_session: Session, stash: FakeStash, run, project: Project
) -> None:
    _set(db_session, project, ProjectStatus.COMPLETED)
    stash.after = lambda request: httpx.Response(502) if request.url.path.endswith("/archives") else None
    run(NOW + timedelta(minutes=1))
    stash.after = lambda request: None

    run(NOW + timedelta(hours=1))

    assert stash.requests.count(("POST", "archives")) == 3  # the submission's, the lost one and the retry
    assert len(stash.archives) == 2
    [last] = stash_archives.last_for_project(db_session, project)
    assert last.archive_id == "arc_2"


@pytest.mark.parametrize("dies_on", ["DELETE", "POST"])
def test_a_worker_that_dies_during_the_stop_still_leaves_one_archive(
    db_session: Session, stash: FakeStash, run, project: Project, dies_on: str
) -> None:
    _set(db_session, project, ProjectStatus.COMPLETED)

    def after(request: httpx.Request) -> None:
        if request.method == dies_on:
            raise Crash

    stash.after = after
    with pytest.raises(Crash):
        run(NOW + timedelta(minutes=1))
    db_session.rollback()
    stash.after = lambda request: None

    run(NOW + timedelta(minutes=1) + LEASE)
    run(NOW + timedelta(days=1))

    assert len(stash.archives) == 2
    assert len(stash_archives.last_for_project(db_session, project)) == 1


def test_a_follow_that_starts_again_gets_an_archive_for_each_stop(
    db_session: Session, stash: FakeStash, run, project: Project
) -> None:
    project.repo_url = f"{REPO}-2"  # an amendment moves the project to another repository
    stash.head = "before the move"
    _sync(db_session, project)
    run(NOW + timedelta(hours=1))
    project.repo_url = REPO  # and a later one back
    _sync(db_session, project)
    run(NOW + timedelta(hours=2))
    stash.head = "the end"
    project.status = ProjectStatus.COMPLETED
    _sync(db_session, project)
    run(NOW + timedelta(hours=3))

    last = [row for row in stash_archives.last_for_project(db_session, project) if row.url == REPO]
    kept = {archive["id"]: archive["revision"] for archive in stash.archives.values()}
    assert [kept[row.archive_id] for row in last] == ["before the move", "the end"]


def _sync(db_session: Session, project: Project) -> None:
    stash_follows.sync(db_session, project)
    db_session.commit()


@pytest.mark.parametrize(("state", "reason"), [("ended", "ended"), ("stopped", "archive_limit")])
def test_a_follow_stash_ended_gets_its_last_archive_when_krater_stops_it(
    db_session: Session, stash: FakeStash, run, project: Project, state: str, reason: str
) -> None:
    [row] = stash_follows.for_project(db_session, project)
    assert stash.follow is not None
    stash.follow.update(state=state, stop_reason=reason)
    row.follow_state, row.stop_reason = state, reason
    stash.head = "pushed after stash ended it"

    _set(db_session, project, ProjectStatus.COMPLETED)
    run(NOW + timedelta(minutes=1))
    run(NOW + timedelta(days=1))

    assert stash.heads() == ["first", "pushed after stash ended it"]


def test_a_stop_overruled_by_a_renewal_makes_no_archive(
    db_session: Session, stash: FakeStash, run, project: Project
) -> None:
    _set(db_session, project, ProjectStatus.COMPLETED)

    def after(request: httpx.Request) -> None:
        if request.method == "DELETE":
            _set(db_session, project, ProjectStatus.APPROVED)

    stash.after = after
    run(NOW + timedelta(minutes=1))

    assert stash.follow is not None and stash.follow["state"] == "active"
    assert stash.heads() == ["first"]


def test_a_follow_whose_start_failed_gets_its_last_archive_too(
    db_session: Session, stash: FakeStash, run, member: Actor
) -> None:
    project = new_project(db_session, member, title="Rover", write_up="A rover.", repo_url=REPO)
    project.current_revision.submitted_at = NOW - timedelta(days=1)
    project.status = ProjectStatus.APPROVED
    stash.refuse_follows = True
    _sync(db_session, project)
    run(NOW)
    stash.head = "last push"

    _set(db_session, project, ProjectStatus.COMPLETED)  # Stash may have the follow, so the stop looks it up
    run(NOW + timedelta(hours=1))
    run(NOW + timedelta(days=1))

    assert stash.follow is None
    assert stash.heads() == ["last push"]


def test_unfinished_last_archives_do_not_hold_up_the_submitted_links(
    db_session: Session, stash: FakeStash, run, project: Project
) -> None:
    [submitted] = stash_archives.for_project(db_session, project)
    _set(db_session, project, ProjectStatus.COMPLETED)
    run(NOW + timedelta(seconds=30))
    [last] = stash_archives.last_for_project(db_session, project)
    assert (submitted.archive_status, last.archive_status) == ("queued", "queued")

    assert next_unfinished(db_session, set(), now=NOW + timedelta(hours=1)) is submitted  # looked at longest ago


def test_published_work_listed_again_is_copied_again(
    db_session: Session, stash: FakeStash, run, project: Project, member: Actor
) -> None:
    dataset = "https://huggingface.co/datasets/someone/rover-data"
    update = project_updates.post(db_session, member, project=project, body="Published.", links=[dataset])
    db_session.commit()
    run(NOW + timedelta(minutes=1))
    stash.head = "more rows"
    again = project_updates.post(db_session, member, project=project, body="More rows.", links=[dataset])
    db_session.commit()
    run(NOW + timedelta(minutes=2))

    assert {key: archive["revision"] for key, archive in stash.archives.items() if key[1] == dataset} == {
        (f"{project.id}/update/{update.id}", dataset): "first",
        (f"{project.id}/update/{again.id}", dataset): "more rows",
    }
    shown = [stash_archives.display(row) for row in stash_archives.outputs_for_project(db_session, project)]
    assert all(line.page_url for line in shown)
