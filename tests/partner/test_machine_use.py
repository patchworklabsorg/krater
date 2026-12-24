"""A partner machine's own use, as its agent says with a poll (`krater.compute.machine_use`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.compute import machine_use
from krater.models import PartnerMachine, PartnerMachineMetric
from krater.worker import app as worker
from tests.partner.support import make_sites, poll

NOW = datetime(2026, 10, 11, 7, 0, tzinfo=UTC)
GB = 1024**3
USE = {
    "age_seconds": 12.3,
    "seconds": 60,
    "cpu_percent": 41.2,
    "cpu_peak_percent": 88.0,
    "cpu_cores": 64,
    "mem_bytes": 10 * GB,
    "mem_total_bytes": 256 * GB,
    "disk_used_bytes": 100 * GB,
    "disk_total_bytes": 1000 * GB,
    "net_in_bps": 1000.0,
    "net_out_bps": 2000.0,
    "net_speed_bps": 125_000_000,
    "gpus": [
        {
            "index": 0,
            "util": 97.0,
            "mem_bytes": GB,
            "mem_total_bytes": 24 * GB,
            "temp_c": 66.0,
            "power_w": 310.0,
            "power_limit_w": 350.0,
        }
    ],
}


def _machine(db_session) -> PartnerMachine:
    return db_session.scalar(sa.select(PartnerMachine).execution_options(populate_existing=True))


def _rows(db_session) -> list[PartnerMachineMetric]:
    stmt = sa.select(PartnerMachineMetric).order_by(PartnerMachineMetric.sampled_at)
    return list(db_session.scalars(stmt.execution_options(populate_existing=True)))


def test_a_reading_is_kept_on_the_machine_and_in_its_history(db_session) -> None:
    poll(db_session, make_sites(), NOW, use=USE)

    machine, [row] = _machine(db_session), _rows(db_session)
    assert machine.use_at == NOW - timedelta(seconds=12.3) == row.sampled_at
    assert machine.use["cpu_percent"] == 41.2 and machine.use["gpus"][0]["util"] == 97.0
    assert row.machine_id == machine.id and row.cpu_cores == 64 and row.mem_total_bytes == 256 * GB
    assert row.net_speed_bps == 125_000_000 and row.gpus[0]["power_limit_w"] == 350.0


def test_an_agent_without_use_stores_nothing(db_session) -> None:
    poll(db_session, make_sites(), NOW)

    assert _machine(db_session).use is None and _machine(db_session).use_at is None and _rows(db_session) == []


def test_the_history_has_one_row_per_five_minutes_whatever_the_agent_sends(db_session) -> None:
    sites = make_sites()
    for seconds in range(0, 601, 5):
        poll(db_session, sites, NOW + timedelta(seconds=seconds), use={**USE, "age_seconds": 0})
    # An older reading after a newer one changes neither.
    poll(db_session, sites, NOW + timedelta(seconds=605), use={**USE, "age_seconds": 250, "cpu_percent": 1})

    assert [row.sampled_at - NOW for row in _rows(db_session)] == [timedelta(minutes=m) for m in (0, 5, 10)]
    assert _machine(db_session).use["cpu_percent"] == 41.2


def test_nothing_current_is_kept_while_the_partner_uses_the_machine(db_session) -> None:
    sites = make_sites()
    poll(db_session, sites, NOW, use=USE)
    poll(db_session, sites, NOW + timedelta(minutes=10), available=False, use=USE)

    machine = _machine(db_session)
    assert machine.use is None and machine.use_at is None and len(_rows(db_session)) == 1
    # SQL nulls, not JSON ones.
    assert db_session.scalar(sa.select(sa.func.count()).where(PartnerMachine.use.is_(None))) == 1


def test_nothing_is_kept_outside_the_sites_hours(db_session) -> None:
    sites = make_sites()  # 06:00 to 14:00
    poll(db_session, sites, NOW, use=USE)
    poll(db_session, sites, NOW.replace(hour=14, minute=1), use=USE)

    machine = _machine(db_session)
    assert machine.available and machine.use is None and machine.use_at is None and len(_rows(db_session)) == 1


@pytest.mark.parametrize(
    "use",
    [
        None,
        "busy",
        [USE],
        {},
        {"age_seconds": 1},
        {"cpu_percent": 40},
        {**USE, "age_seconds": 301},
        {**USE, "age_seconds": -1},
        {**USE, "age_seconds": "1"},
        {**USE, "age_seconds": float("nan")},
        {**USE, "age_seconds": 10**400},
        {"age_seconds": 1, "cpu_percent": 10**400, "mem_bytes": float("inf"), "net_in_bps": -1, "gpus": "two"},
        {"age_seconds": 1, "cpu_percent": True, "cpu_cores": "64", "gpus": [1, {"index": 10**400}]},
    ],
)
def test_a_reading_that_says_nothing_usable_is_dropped(db_session, use) -> None:
    answer = poll(db_session, make_sites(), NOW, use=use)

    assert "jobs" in answer and _machine(db_session).use is None and _rows(db_session) == []


def test_a_bad_figure_loses_only_itself(db_session) -> None:
    gpus = [{"index": n, "util": 50, "address": "10.77.1.9"} for n in range(40)]
    bad = {**USE, "cpu_percent": 101, "mem_bytes": -5, "disk_used_bytes": 10**30, "net_in_bps": float("nan")}
    poll(db_session, make_sites(), NOW, use={**bad, "gpus": gpus, "address": "10.77.1.9"})

    [row] = _rows(db_session)
    assert row.cpu_percent is None and row.mem_bytes is None and row.disk_used_bytes is None and row.net_in_bps is None
    assert row.net_out_bps == 2000.0 and len(row.gpus) == 16
    assert "10.77.1.9" not in json.dumps([_machine(db_session).use, row.gpus])


def test_old_rows_go_with_the_job_metrics(db_session, monkeypatch) -> None:
    sites = make_sites()
    poll(db_session, sites, NOW - timedelta(days=31), use=USE)
    poll(db_session, sites, NOW - timedelta(days=29), use=USE)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(worker, "get_sessionmaker", lambda: lambda: db_session)

    worker.compute_metrics_cleanup(int(NOW.timestamp()))

    assert [row.sampled_at.date() for row in _rows(db_session)] == [(NOW - timedelta(days=29)).date()]
    assert machine_use.delete_old(db_session, now=NOW, days=30) == 0
