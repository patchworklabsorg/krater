"""The staff-only record of a result archive in Stash (`krater.stash.results`), against a fake Stash that keeps one
record for each project, as Stash's `ResultsController` does."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.orm import Session

from krater.models import Project, ResultArchive, ResultArchiveFile, ResultArchiveState
from krater.services import result_archive
from krater.services.actor import GROUP_ADMIN, Actor
from krater.stash import StashClient
from krater.stash.sender import DeliveryResult, deliver
from krater.weave import StubWeaveClient
from tests.factories import new_project

STASH_URL = "https://stash.test"
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


class FakeStash:
    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.requests: list[tuple[str, str]] = []
        #: What to answer in place of doing the work.
        self.answer: httpx.Response | Exception | None = None
        #: Runs after Stash did the work and before Krater hears of it.
        self.after: Callable[[], None] = lambda: None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer is not None:
            return self.answer
        project = request.url.path.removeprefix("/api/v1/results/")
        if request.method == "DELETE":
            known = self.records.pop(project, None)
            response = httpx.Response(204) if known else httpx.Response(404, json={"error": "not_found"})
        else:
            known = project in self.records
            self.records[project] = json.loads(request.content)
            response = httpx.Response(200 if known else 201, json={"id": "res_1", "project": project})
        self.after()
        return response


@pytest.fixture
def stash() -> FakeStash:
    return FakeStash()


@pytest.fixture
def run(db_session: Session, stash: FakeStash, weave_stub: StubWeaveClient) -> Callable[..., DeliveryResult]:
    client = StashClient(STASH_URL, http_client=httpx.Client(transport=httpx.MockTransport(stash.handler)))

    def _run(at: datetime = NOW) -> DeliveryResult:
        return deliver(db_session, client, weave_stub, limit=30, base_url="https://krater.test/", now=lambda: at)

    return _run


@pytest.fixture
def project(db_session: Session, member: Actor) -> Project:
    return new_project(db_session, member, title="Rover")


@pytest.fixture
def archive(db_session: Session, project: Project) -> ResultArchive:
    row = ResultArchive(project_id=project.id, state=ResultArchiveState.ARCHIVED, archived_at=NOW)
    db_session.add(row)
    db_session.flush()
    for name, size in (("manifest.json", 5), ("jobs/1/outputs/model.pt", 7)):
        db_session.add(
            ResultArchiveFile(archive_id=row.id, name=name, size_bytes=size, sha256="a" * 64, archived_at=NOW)
        )
    db_session.commit()
    return row


@pytest.fixture
def admin(make_actor) -> Actor:
    return make_actor(groups=frozenset({GROUP_ADMIN}))


def test_an_archive_gets_one_record_with_its_files_and_a_link_to_the_admin_page(run, stash, project, archive) -> None:
    assert run().results_sent == 1
    assert run(NOW + timedelta(days=1)).results_sent == 0

    assert stash.requests == [("PUT", f"/api/v1/results/{project.id}")]
    record = stash.records[str(project.id)]
    assert record["url"] == f"https://krater.test/admin/archives/{archive.id}"
    assert record["files"] == [
        {"name": "jobs/1/outputs/model.pt", "size_bytes": 7, "sha256": "a" * 64},
        {"name": "manifest.json", "size_bytes": 5, "sha256": "a" * 64},
    ]
    assert record["reference"] == {
        "patch": "ganymede",
        "project_title": "Rover",
        "submitter": project.submitter.weave_sub,
        "team": project.submitter.weave_sub,
        "project_url": f"https://krater.test/projects/{project.id}",
    }


@pytest.mark.parametrize("state", [ResultArchiveState.PENDING, ResultArchiveState.NEEDS_DECISION])
def test_an_archive_that_is_not_made_yet_gets_no_record(db_session, run, stash, archive, state) -> None:
    archive.state = state
    db_session.commit()

    run()
    archive.state = ResultArchiveState.REMOVED  # cancelled before Stash heard of it
    db_session.commit()
    run()

    assert stash.requests == []


def test_a_removed_archive_loses_its_record(db_session, run, stash, project, archive, admin) -> None:
    run()
    result_archive.remove(db_session, admin, archive=archive, reason="the team asked", now=NOW)
    db_session.commit()

    assert run().results_sent == 1
    assert stash.records == {}
    run(NOW + timedelta(days=1))
    assert [method for method, _ in stash.requests] == ["PUT", "DELETE"]


def test_a_removal_while_stash_answers_takes_the_record_away_again(
    db_session, run, stash, project, archive, admin
) -> None:
    def remove() -> None:
        stash.after = lambda: None
        result_archive.remove(db_session, admin, archive=archive, reason="the team asked", now=NOW)
        db_session.commit()

    stash.after = remove
    run()

    assert [method for method, _ in stash.requests] == ["PUT", "DELETE"]
    assert stash.records == {}


@pytest.mark.parametrize("answer", [httpx.Response(503), httpx.ConnectError("down"), httpx.Response(200, text="proxy")])
def test_while_stash_is_down_the_record_waits_and_a_removal_still_reaches_it(
    db_session, run, stash, archive, admin, answer
) -> None:
    stash.answer = answer
    result = run()
    assert (result.results_sent, result.results_retried, result.results_fault, result.stopped) == (0, 1, None, None)
    run(NOW + timedelta(seconds=29))
    assert len(stash.requests) == 1
    assert archive.state is ResultArchiveState.ARCHIVED

    # Krater never heard if Stash made the record, so it asks to remove it. Stash has none: that is done too.
    result_archive.remove(db_session, admin, archive=archive, reason="the team asked", now=NOW)
    db_session.commit()
    stash.answer = None
    assert run(NOW + timedelta(seconds=30)).results_sent == 1
    assert run(NOW + timedelta(days=1)).results_sent == 0
    assert [method for method, _ in stash.requests] == ["PUT", "DELETE"]


@pytest.mark.parametrize("status", [413, 422])
def test_a_refused_record_is_not_sent_again(run, stash, archive, status) -> None:
    stash.answer = httpx.Response(status, json={"error": "invalid"})

    assert run().results_fault == "refused"
    run(NOW + timedelta(days=1))

    assert len(stash.requests) == 1
    assert (archive.stash_record, archive.stash_last_error) == ("refused", "invalid")
    assert archive.state is ResultArchiveState.ARCHIVED


@pytest.mark.parametrize(
    ("answer", "stopped", "fault"),
    [
        (httpx.Response(429, headers={"Retry-After": "7"}), "rate_limited", None),
        (httpx.Response(401, json={"error": "invalid_token"}), None, "http_401"),
        (httpx.Response(403, json={"error": "client_not_allowed"}), None, "http_403"),
        # A Stash without this API yet: no alert.
        (httpx.Response(404, text="Not Found"), None, None),
    ],
)
def test_a_fault_waits_and_only_the_setup_is_reported(run, stash, archive, answer, stopped, fault) -> None:
    stash.answer = answer
    result = run()
    assert (result.stopped, result.results_fault, result.results_retried) == (stopped, fault, 1)

    stash.answer = None
    assert run(NOW + timedelta(minutes=1)).results_sent == 1
