"""Models that a team has Krater fetch before a job names them."""

# ruff: noqa: F811 - pytest takes fixtures by name
from __future__ import annotations

from datetime import timedelta

import pytest

from krater.compute import model_fetch
from krater.hub import FakeHub
from krater.models import ProjectStatus, User
from krater.services import model_requests
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from tests.compute.conftest import current_weave

# Its fixtures: a fake Hugging Face, room in the storage, a job and a run of the worker.
from tests.compute.test_models import TINY, fetch, hub, room, store, submit  # noqa: F401
from tests.compute.test_scheduler import NOW


@pytest.fixture
def ask(db_session, member, project, store):
    def wish(name=TINY, now=NOW):
        found = model_requests.request(
            db_session, member, project=project, name=name, store=store, weave_client=current_weave[0], now=now
        )
        db_session.commit()
        return found

    return wish


def _other(hub: FakeHub, name: str) -> str:
    hub.models[name] = {"config.json": b"{}", "model.safetensors": hub.models[TINY]["model-00001-of-00003.safetensors"]}
    return name


def test_a_model_comes_without_a_job_and_the_job_then_waits_for_nothing(ask, fetch, submit) -> None:
    row = ask()
    assert model_requests.shown(row, now=NOW)["state"] == "waiting"
    assert fetch() is row.model and row.model.ready
    assert model_requests.shown(row, now=NOW)["state"] == "ready"
    assert submit().model.ready


def test_the_models_of_jobs_come_first(ask, fetch, submit, hub) -> None:
    row = ask()
    job = submit(_other(hub, "acme/second"))
    assert fetch() is job.model and not row.model.ready
    assert fetch() is row.model


def test_a_cancelled_or_an_old_wish_is_not_fetched(db_session, member, project, ask, fetch) -> None:
    row = ask()
    assert fetch(NOW + model_fetch.ASKED_FOR + timedelta(minutes=1)) is None
    late = NOW + model_fetch.ASKED_FOR + timedelta(minutes=1)
    assert model_requests.shown(row, now=late)["state"] == "gone"
    ask(now=late)  # asking again counts anew
    model_requests.cancel(db_session, member, project=project, request_id=row.id, now=late)
    assert fetch(late) is None and model_requests.listed(db_session, project, now=late) == []
    assert ask(now=late).id == row.id and fetch(late).ready


def test_cancelling_ends_a_download_but_not_one_that_a_job_waits_for(
    db_session,
    member,
    project,
    ask,
    fetch,
    submit,
    monkeypatch,
    hub,
) -> None:
    monkeypatch.setattr(model_fetch, "PROGRESS_SECONDS", 0.0)
    row = ask()

    def cancel() -> bool:
        if row.model.done and row.cancelled_at is None:
            model_requests.cancel(db_session, member, project=project, request_id=row.id, now=NOW)
        return False

    assert fetch(should_stop=cancel) is row.model and row.model.state == "pending"
    submit()
    ask()
    assert fetch(should_stop=cancel).ready


def test_a_failed_one_says_why_and_is_tried_again_when_asked(ask, fetch, hub) -> None:
    row, now = ask(), NOW
    hub.down = True
    fetch(now)
    assert "tries again soon" in model_requests.shown(row, now=now)["note"]
    while row.model.state == "pending":
        now = row.model.next_try_at
        fetch(now)
    said = model_requests.shown(row, now=now)
    assert said["state"] == "failed" and said["note"].startswith("Hugging Face didn't answer")
    hub.down = False
    ask(now=now)
    assert fetch(now).ready


def test_a_project_has_only_a_few_on_their_way(ask, fetch, hub, monkeypatch) -> None:
    monkeypatch.setattr(model_requests, "MOST", 1)
    ask()
    second = _other(hub, "acme/second")
    with pytest.raises(ValidationFailed, match="already fetches 1 models"):
        ask(second)
    ask()  # the same one again is no second one
    fetch()
    assert not ask(second).model.ready


def test_who_may_ask_and_when(db_session, project, ask, store, member) -> None:
    stranger = User(weave_sub="stranger")
    db_session.add(stranger)
    db_session.flush()
    with pytest.raises(NotAllowed):
        model_requests.request(
            db_session, Actor(user=stranger, groups=member.groups), project=project, name=TINY, store=store,
            weave_client=current_weave[0], now=NOW,
        )  # fmt: skip
    project.status = ProjectStatus.WITHDRAWN
    db_session.commit()
    with pytest.raises(InvalidState):
        ask()
