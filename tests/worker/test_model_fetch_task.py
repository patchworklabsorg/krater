"""The worker's `model_fetch`: it starts the jobs that waited, goes on with what is left, and says what failed."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from krater.config import get_settings
from krater.worker import app as worker_app

CONTEXT = SimpleNamespace(should_abort=lambda: False)


@pytest.fixture(autouse=True)
def on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_store_capacity_gb", 100)


def _run(found):
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app._report_failure") as report,
        patch(
            "krater.worker.app.compute_model_fetch.run_next",
            side_effect=[found] if not isinstance(found, Exception) else found,
        ),
    ):
        worker_app.model_fetch(CONTEXT, 0)
    return report


def test_a_model_that_is_there_starts_its_jobs(compute_kicks, model_kicks) -> None:
    report = _run(SimpleNamespace(id="m", state="ready", next_try_at=None))
    assert compute_kicks == ["compute"] and model_kicks == ["model"] and not report.called


def test_one_that_is_half_there_goes_on_at_once_and_one_that_failed_waits(compute_kicks, model_kicks) -> None:
    _run(SimpleNamespace(id="m", state="pending", next_try_at=None))
    assert model_kicks == ["model"]
    _run(SimpleNamespace(id="m", state="pending", next_try_at="later"))
    _run(None)
    assert model_kicks == ["model"] and compute_kicks == []


def test_a_failure_is_reported_without_the_models_name(model_kicks) -> None:
    report = _run(SimpleNamespace(id="m-1", state="failed", next_try_at=None, name="acme/x", error="acme/x is gone"))
    key, message = report.call_args.args
    assert key == "model_fetch" and "m-1" in message and "acme" not in message
    assert _run(RuntimeError("x")).call_args.args[0] == "model_fetch"


@pytest.mark.parametrize(
    ("given", "runs"),
    [
        ({"concurrency": 2}, 3),
        ({"concurrency": 2, "queues": ["default", "images"]}, 3),
        ({"concurrency": 2, "queues": ["default"]}, 2),
        ({}, None),
    ],
)
def test_it_has_a_place_of_its_own_in_the_worker(given, runs) -> None:
    with patch.object(worker_app.app, "_worker") as worker:
        worker.return_value.run = AsyncMock()
        asyncio.run(worker_app.app.run_worker_async(**given))
    assert worker.call_args.kwargs.get("concurrency") == runs


def test_it_does_nothing_where_no_models_are_stored(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_model_store_percent", 0)
    with patch("krater.worker.app.compute_model_fetch.run_next") as run_next:
        worker_app.model_fetch(CONTEXT, 0)
    run_next.assert_not_called()


@pytest.mark.parametrize(
    ("port", "found", "asks", "again"), [(None, None, 0, []), (21099, "m", 1, ["model"]), (21099, None, 1, [])]
)
def test_with_nothing_to_fetch_older_models_get_sums_while_sharing_is_on(model_kicks, port, found, asks, again) -> None:
    with (
        patch("krater.worker.app.model_sharing.port", return_value=port),
        patch("krater.worker.app.compute_model_fetch.add_sums", return_value=found) as add_sums,
    ):
        report = _run(None)
    assert add_sums.call_count == asks and model_kicks == again and not report.called
