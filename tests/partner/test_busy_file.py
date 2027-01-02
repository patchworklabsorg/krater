"""Busy times from a file that something outside Krater writes (`krater.partner.busy_file`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from krater.partner import busy_file, sites
from krater.partner.sites import BusyTimes

CODE = "PTN-4821"
NOW = datetime.now(UTC).replace(microsecond=0)
HOUR = timedelta(hours=1)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(busy_file, "get_settings", lambda: SimpleNamespace(partner_busy_dir=str(tmp_path)))
    return tmp_path


def _write(folder, *spans, fetched_at=NOW, until=NOW + timedelta(days=29), wrong=None) -> None:
    data = {
        "fetched_at": fetched_at.isoformat(),
        "until": until.isoformat(),
        "busy": [[start.isoformat(), end.isoformat()] for start, end in spans],
    }
    (folder / f"{CODE}.json").write_text(json.dumps(data | (wrong or {})))


def _ask():
    return busy_file.busy(CODE, NOW - timedelta(days=1), NOW + sites.HORIZON)


def test_a_site_is_busy_when_its_file_says_so_and_from_when_the_file_is_a_day_old(folder) -> None:
    event = (NOW + 2 * HOUR, NOW + 5 * HOUR)
    _write(folder, event, (NOW + timedelta(days=20), NOW + timedelta(days=21)))

    assert _ask() == [event, (NOW + busy_file.MAX_AGE, NOW + sites.HORIZON)]


def test_a_site_can_be_busy_until_further_notice(folder) -> None:
    _write(folder, wrong={"busy": [[NOW.isoformat(), "9999-12-31T23:59:59-05:00"]]})

    assert _ask()[0] == (NOW, datetime.max.replace(tzinfo=UTC))


def test_an_old_file_closes_the_site_at_a_time_known_in_advance(folder, caplog, monkeypatch) -> None:
    # Alembic's `fileConfig` (run by the `engine` fixture) disables loggers that already exist.
    monkeypatch.setattr(busy_file.logger, "disabled", False)
    site = sites.parse(
        {
            "sites": [
                {
                    "code": CODE,
                    "token_sha256": "0" * 64,
                    "timezone": "UTC",
                    "windows": [{"days": list(sites.DAYS), "start": "00:00", "end": "00:00"}],
                    "busy_source": "krater.partner.busy_file:busy",
                }
            ]
        }
    ).sites[0]

    _write(folder, fetched_at=NOW - busy_file.MAX_AGE + 2 * HOUR)
    spans, known = BusyTimes().get(site, NOW)
    assert known and site.open_until(NOW, spans) == NOW + 2 * HOUR
    assert not caplog.records

    _write(folder, fetched_at=NOW - busy_file.MAX_AGE - HOUR)
    spans, known = BusyTimes().get(site, NOW)
    assert known and site.open_until(NOW, spans) is None
    assert "out of date" in caplog.text


def test_a_file_speaks_only_for_the_time_its_writer_looked_at(folder) -> None:
    _write(folder, until=NOW + 3 * HOUR)

    assert _ask() == [(NOW + 3 * HOUR, NOW + sites.HORIZON)]


@pytest.mark.parametrize(
    "wrong",
    [
        {"fetched_at": "2027-01-05T00:00:00"},
        {"fetched_at": (NOW + HOUR).isoformat()},
        {"busy": [["2027-01-05T02:00:00+00:00", "2027-01-05T01:00:00+00:00"]]},
        {"busy": [["2027-01-05T02:00:00+00:00"]]},
        {"busy": [["2027-01-05T02:00:00+00:00", "2027-01-05T02:00:00+00:00"]]},
        {"busy": None},
        {"busy": {}},
        {"busy": ""},
        {"busy": {"2027-01-05T01:00:00+00:00": 1, "2027-01-05T02:00:00+00:00": 1}},
        {"busy": [{"2027-01-05T01:00:00+00:00": 1, "2027-01-05T02:00:00+00:00": 1}]},
    ],
)
def test_a_file_that_is_wrong_in_any_part_is_an_error(folder, wrong) -> None:
    _write(folder, wrong=wrong)

    with pytest.raises((ValueError, TypeError)):
        _ask()


def test_no_file_or_no_folder_is_an_error_and_not_a_free_site(folder, monkeypatch) -> None:
    with pytest.raises(FileNotFoundError):
        _ask()
    monkeypatch.setattr(busy_file, "get_settings", lambda: SimpleNamespace(partner_busy_dir=""))
    with pytest.raises(ValueError, match="KRATER_PARTNER_BUSY_DIR"):
        _ask()
