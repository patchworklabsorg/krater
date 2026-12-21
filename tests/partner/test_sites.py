"""Partner sites: codes, the sites file, windows, blackouts and busy sources (`krater.partner.sites`)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from krater.partner import sites
from krater.partner.sites import BusyTimes, SitesError

TOKEN = "agent-token-for-tests"


def _entry(**overrides) -> dict:
    entry = {
        "code": "PTN-4821",
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "timezone": "America/New_York",
        # Nights, Monday to Friday, 22:00 to 07:00 the next morning.
        "windows": [{"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:00", "end": "07:00"}],
    }
    entry.update(overrides)
    return entry


def _site(**overrides) -> sites.Site:
    return sites.parse({"sites": [_entry(**overrides)]}).sites[0]


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


# -- Codes ---------------------------------------------------------------------------------------------------


def test_a_new_code_is_ptn_and_four_digits_and_never_one_already_given() -> None:
    taken = {f"PTN-{n:04d}" for n in range(9_999)}  # every code but PTN-9999

    assert sites.new_code(taken) == "PTN-9999"
    assert sites.CODE_RE.match(sites.new_code(()))


def test_new_code_refuses_once_every_code_is_taken() -> None:
    with pytest.raises(SitesError):
        sites.new_code({f"PTN-{n:04d}" for n in range(10_000)})


def test_new_site_skips_codes_in_the_file_including_ended_ones_and_keeps_only_the_hash(tmp_path) -> None:
    path = tmp_path / "sites.json"
    path.write_text(json.dumps({"sites": [_entry(ended=True)]}))

    code, token, entry = sites.new_site(str(path))

    assert code != "PTN-4821" and sites.CODE_RE.match(code)
    assert entry["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(entry)


# -- The file ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"code": "PTN-12"}, "PTN- and four digits"),
        ({"code": "ACME-1234"}, "PTN- and four digits"),
        ({"token_sha256": "abc"}, "token_sha256"),
        ({"timezone": "Mars/Base"}, "timezone"),
        ({"windows": [{"days": ["someday"], "start": "22:00", "end": "07:00"}]}, "days"),
        ({"windows": [{"days": ["mon"], "start": "10pm", "end": "07:00"}]}, "HH:MM"),
        ({"blackouts": [{"start": "2027-01-10T18:00:00", "end": "2027-01-10T19:00:00"}]}, "UTC offset"),
        ({"blackouts": [{"start": "2027-01-10T19:00:00+00:00", "end": "2027-01-10T18:00:00+00:00"}]}, "ends before"),
        ({"busy_source": "no_function_here"}, "module:function"),
    ],
)
def test_a_wrong_site_is_refused_with_its_reason(overrides: dict, message: str) -> None:
    with pytest.raises(SitesError, match=message):
        sites.parse({"sites": [_entry(**overrides)]})


def test_two_sites_may_not_share_a_code_or_a_token() -> None:
    with pytest.raises(SitesError, match="twice"):
        sites.parse({"sites": [_entry(), _entry()]})
    with pytest.raises(SitesError, match="share a token"):
        sites.parse({"sites": [_entry(), _entry(code="PTN-0007")]})


def test_errors_never_carry_the_token(tmp_path) -> None:
    with pytest.raises(SitesError) as caught:
        sites.parse({"sites": [_entry(timezone="Nowhere/Here")]})
    assert TOKEN not in str(caught.value) and _entry()["token_sha256"] not in str(caught.value)
    assert TOKEN not in repr(_site())


def test_a_blank_path_means_no_sites_and_a_missing_file_is_an_error(tmp_path) -> None:
    assert sites.load("").sites == ()
    with pytest.raises(SitesError, match="can't read"):
        sites.load(str(tmp_path / "missing.json"))


def test_current_reads_a_changed_file_again_and_keeps_the_last_good_one(tmp_path) -> None:
    path = tmp_path / "sites.json"
    path.write_text(json.dumps({"sites": [_entry()]}))
    assert sites.current(str(path)).get("PTN-4821") is not None

    path.write_text(json.dumps({"sites": [_entry(code="PTN-0042")]}))
    later = path.stat().st_mtime + 5
    import os

    os.utime(path, (later, later))
    assert sites.current(str(path)).get("PTN-0042") is not None

    path.write_text("{ not json")
    os.utime(path, (later + 5, later + 5))
    assert sites.current(str(path)).get("PTN-0042") is not None  # the last good file


# -- Tokens --------------------------------------------------------------------------------------------------


def test_an_agent_token_finds_its_site_and_an_ended_sites_token_finds_nothing() -> None:
    live = sites.parse({"sites": [_entry()]})
    ended = sites.parse({"sites": [_entry(ended=True)]})

    assert live.for_token(TOKEN).code == "PTN-4821"
    assert live.for_token("wrong") is None
    assert live.for_token("") is None
    assert ended.for_token(TOKEN) is None


# -- Windows -------------------------------------------------------------------------------------------------


def test_a_night_window_is_open_from_its_start_to_the_next_morning() -> None:
    site = _site()
    monday_night = _at("2027-01-04T23:00:00-05:00")

    assert site.open_until(monday_night) == _at("2027-01-05T07:00:00-05:00")
    assert site.open_until(_at("2027-01-05T12:00:00-05:00")) is None  # Tuesday noon
    assert site.open_until(_at("2027-01-05T06:59:00-05:00")) == _at("2027-01-05T07:00:00-05:00")
    assert site.open_until(_at("2027-01-05T07:00:00-05:00")) is None  # closed at its end


def test_a_window_follows_the_sites_clock_across_daylight_saving() -> None:
    site = _site(windows=[{"days": ["sun"], "start": "01:00", "end": "05:00"}])
    # 2027-03-14: clocks go from 02:00 to 03:00 in New York, so the window is three hours long.
    opens = _at("2027-03-14T01:00:00-05:00")

    assert site.open_until(opens) == _at("2027-03-14T05:00:00-04:00")
    assert site.open_until(opens) - opens == timedelta(hours=3)


def test_windows_that_touch_are_one_span() -> None:
    site = _site(
        windows=[
            {"days": ["sat"], "start": "00:00", "end": "00:00"},  # all Saturday
            {"days": ["sun"], "start": "00:00", "end": "12:00"},
        ]
    )

    assert site.open_until(_at("2027-01-09T08:00:00-05:00")) == _at("2027-01-10T12:00:00-05:00")


def test_a_blackout_closes_part_of_a_window() -> None:
    site = _site(blackouts=[{"start": "2027-01-05T01:00:00-05:00", "end": "2027-01-05T03:00:00-05:00"}])

    assert site.open_until(_at("2027-01-04T23:00:00-05:00")) == _at("2027-01-05T01:00:00-05:00")
    assert site.open_until(_at("2027-01-05T02:00:00-05:00")) is None
    assert site.open_until(_at("2027-01-05T03:00:00-05:00")) == _at("2027-01-05T07:00:00-05:00")


def test_busy_times_close_the_window_like_a_blackout() -> None:
    site = _site()
    busy = [(_at("2027-01-05T00:00:00-05:00"), _at("2027-01-05T02:00:00-05:00"))]

    assert site.open_until(_at("2027-01-04T23:00:00-05:00"), busy) == _at("2027-01-05T00:00:00-05:00")


def test_a_site_with_no_windows_is_never_open() -> None:
    assert _site(windows=[]).open_until(_at("2027-01-04T23:00:00-05:00")) is None


# -- Busy sources --------------------------------------------------------------------------------------------


def test_a_busy_source_is_asked_for_the_site_and_cached() -> None:
    calls: list[tuple] = []
    span = (_at("2027-01-05T00:00:00-05:00"), _at("2027-01-05T02:00:00-05:00"))

    def busy(code, start, end):
        calls.append((code, start, end))
        return [span]

    times = BusyTimes(resolve=lambda spec: busy)
    site = _site(busy_source="private_partner:busy")
    now = _at("2027-01-04T22:00:00-05:00")

    assert times.get(site, now) == ([span], True)
    assert times.get(site, now + timedelta(minutes=5)) == ([span], True)
    assert len(calls) == 1 and calls[0][0] == "PTN-4821"
    times.get(site, now + sites.BUSY_CACHE)
    assert len(calls) == 2


def test_a_failing_busy_source_keeps_its_last_answer_and_with_none_is_unknown() -> None:
    state = {"fail": True}
    span = (_at("2027-01-05T00:00:00-05:00"), _at("2027-01-05T02:00:00-05:00"))

    def busy(code, start, end):
        if state["fail"]:
            raise RuntimeError("the booking system is down")
        return [span]

    times = BusyTimes(resolve=lambda spec: busy)
    site = _site(busy_source="private_partner:busy")
    now = _at("2027-01-04T22:00:00-05:00")

    assert times.get(site, now) == ([], False)  # never answered: don't start anything there
    state["fail"] = False
    assert times.get(site, now) == ([], False)  # a failure isn't tried again for a while
    assert times.get(site, now + sites.BUSY_CACHE) == ([span], True)
    state["fail"] = True
    assert times.get(site, now + 2 * sites.BUSY_CACHE) == ([span], True)


def test_a_site_without_a_busy_source_has_no_busy_times() -> None:
    assert BusyTimes().get(_site(), _at("2027-01-04T22:00:00-05:00")) == ([], True)


def test_a_busy_time_without_a_time_zone_counts_as_a_failure() -> None:
    times = BusyTimes(resolve=lambda spec: lambda code, start, end: [(datetime(2027, 1, 5), datetime(2027, 1, 6))])

    assert times.get(_site(busy_source="x:y"), _at("2027-01-04T22:00:00-05:00")) == ([], False)


def test_the_first_site_can_be_made_before_the_file_exists(tmp_path) -> None:
    code, token, entry = sites.new_site(str(tmp_path / "partner-sites.json"))

    assert sites.CODE_RE.match(code) and entry["code"] == code and token
