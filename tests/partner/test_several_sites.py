"""Several partners at once: what one site has, says or gets wrong never reaches another (`krater.partner`)."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.models import PartnerAssignment, PartnerMachine
from krater.partner import agent, sites
from krater.partner.sites import BusyTimes, Sites
from krater.providers import Launch
from krater.providers.types import OfferQuery
from krater.services.errors import NotAllowed
from tests.partner.support import Clock, make_client, price

#: Tuesday 2026-10-13, 12:00 UTC.
NOW = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)
#: Open now: nights in Tokyo (18:00 to 08:00, 09:00 to 23:00 UTC), all day in UTC, mornings in Berlin (to 14:00 UTC).
TOKYO, ALWAYS, BERLIN = "PTN-1111", "PTN-2222", "PTN-3333"
EVERY_DAY = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _token(code: str) -> str:
    return f"token-of-{code}"


def _entry(code: str, timezone: str, start: str, end: str, **more) -> dict:
    return {
        "code": code,
        "token_sha256": hashlib.sha256(_token(code).encode()).hexdigest(),
        "timezone": timezone,
        "windows": [{"days": EVERY_DAY, "start": start, "end": end}],
        **more,
    }


def _entries(**changes) -> list[dict]:
    """The three sites; `changes` by code, with `_` for the dash."""
    entries = [
        _entry(TOKYO, "Asia/Tokyo", "18:00", "08:00"),
        _entry(ALWAYS, "UTC", "00:00", "00:00"),
        _entry(BERLIN, "Europe/Berlin", "06:00", "16:00"),
    ]
    return [{**entry, **changes.get(entry["code"].replace("-", "_"), {})} for entry in entries]


def _sites(**changes) -> Sites:
    return sites.parse({"sites": _entries(**changes)})


def _poll(
    db_session, found, code, *, now=NOW, machine="m-1", gpu="RTX 4090", gpus=1, memory=24_576, jobs=(), **more
) -> dict:
    body = {
        "machine": machine,
        "gpus": [{"name": gpu, "memory_mb": memory}] * gpus,
        "cuda": "12.4",
        "disk_free_gb": 380,
        "jobs": list(jobs),
        **more,
    }
    return agent.poll(db_session, found, _token(code), body, now=now)


def _codes(client, **query) -> list[str]:
    found = client.search_offers(OfferQuery(**{"rental_type": "bid", **query}))
    return sorted(offer.machine_id.partition("/")[0] for offer in found)


def _give(client, machine: str, label: str, num_gpus: int = 1) -> str:
    """A job on `machine` (`PTN-1111/m-1`), as the scheduler gives it."""
    [offer] = client.search_offers(OfferQuery(rental_type="bid", machine_id=machine, num_gpus=num_gpus))
    env = {"KRATER_JOB_TOKEN": f"runner-of-{label}"}
    return client.create_instance(
        offer.id, Launch(image="i", disk_gb=10, label=label, bootstrap="b", env=env, num_gpus=num_gpus)
    )


@pytest.fixture
def three(db_session):
    """Three sites whose machines all call themselves `m-1`, each with one RTX 4090."""
    price(db_session, NOW - timedelta(hours=1), "RTX 4090", 300_000)
    found = _sites()
    for code in (TOKYO, ALWAYS, BERLIN):
        _poll(db_session, found, code)
    return found, make_client(db_session, found, Clock(NOW))


# -- One site's hours and config -------------------------------------------------------------------------------------


def test_each_site_is_open_by_its_own_windows_time_zone_and_blackouts(db_session, three) -> None:
    found, client = three
    assert _codes(client) == [TOKYO, ALWAYS, BERLIN]
    assert _poll(db_session, found, TOKYO)["stop_by"] == "2026-10-13T23:00:00+00:00"
    assert _poll(db_session, found, BERLIN)["stop_by"] == "2026-10-13T14:00:00+00:00"

    blackout = {"start": "2026-10-13T11:00:00+00:00", "end": "2026-10-13T20:00:00+00:00"}
    client.sites = _sites(PTN_1111={"blackouts": [blackout]})
    assert _codes(client) == [ALWAYS, BERLIN]

    later = NOW + timedelta(hours=4)  # 18:00 in Berlin: closed there
    client.sites, client._clock.now = found, later
    for code in (TOKYO, ALWAYS, BERLIN):
        _poll(db_session, found, code, now=later)
    assert _codes(client) == [TOKYO, ALWAYS]


@pytest.mark.parametrize(
    "wrong",
    [
        {"timezone": "Nowhere/Here"},
        {"windows": [{"days": ["someday"], "start": "00:00", "end": "01:00"}]},
        {"blackout": []},  # misspelt
        {"token_sha256": "short"},
    ],
)
def test_a_wrong_entry_affects_only_its_own_site(wrong: dict) -> None:
    data = {"sites": _entries(PTN_2222=wrong)}

    fresh = sites.parse_each(data, Sites())
    assert [site.code for site in fresh.sites] == [TOKYO, BERLIN]
    assert fresh.for_token(_token(ALWAYS)) is None

    running = sites.parse_each(data, _sites())  # the site was fine before: it keeps its last good entry
    assert running.sites == _sites().sites


def test_a_site_that_ended_stays_ended_with_a_wrong_entry() -> None:
    data = {"sites": _entries(PTN_2222={"ended": True, "timezone": "Nowhere/Here"})}

    found = sites.parse_each(data, _sites())

    assert found.for_token(_token(ALWAYS)) is None and ALWAYS in found.codes
    assert found.for_token(_token(BERLIN)).code == BERLIN


def test_a_token_listed_twice_stays_with_the_first_site() -> None:
    copied = _entries()[0]["token_sha256"]

    found = sites.parse_each({"sites": _entries(PTN_3333={"token_sha256": copied})}, Sites())

    assert found.for_token(_token(TOKYO)).code == TOKYO and found.get(BERLIN) is None
    assert found.for_token(_token(ALWAYS)).code == ALWAYS


def test_the_running_file_keeps_the_other_sites_when_one_entry_goes_wrong(tmp_path) -> None:
    path = tmp_path / "sites.json"
    path.write_text(json.dumps({"sites": _entries(PTN_1111={"timezone": "Nowhere/Here"})}))

    assert {site.code for site in sites.current(str(path)).sites} == {ALWAYS, BERLIN}


def test_ending_one_sites_token_stops_only_that_site(db_session, three) -> None:
    ended = _sites(PTN_1111={"ended": True})

    with pytest.raises(NotAllowed):
        _poll(db_session, ended, TOKYO)
    assert _poll(db_session, ended, ALWAYS)["jobs"] == []
    assert _codes(make_client(db_session, ended, Clock(NOW))) == [ALWAYS, BERLIN]


# -- Busy sources ----------------------------------------------------------------------------------------------------


def test_each_site_asks_its_own_busy_source_and_a_failing_one_closes_only_its_site(db_session, three) -> None:
    def fails(code, start, end):
        raise RuntimeError("no answer")

    def busy(code, start, end):
        return [(NOW + timedelta(minutes=30), NOW + timedelta(hours=1))] if code == BERLIN else []

    found = _sites(
        PTN_1111={"busy_source": "a:fails"}, PTN_2222={"busy_source": "b:busy"}, PTN_3333={"busy_source": "b:busy"}
    )
    source = BusyTimes(resolve={"a:fails": fails, "b:busy": busy}.__getitem__)

    # Tokyo's source fails, and Berlin is busy within the hour a new job needs.
    assert _codes(make_client(db_session, found, Clock(NOW), busy=source)) == [ALWAYS]


def test_a_busy_source_that_hangs_is_a_failure_and_doesnt_hold_up_the_others(db_session, three, monkeypatch) -> None:
    monkeypatch.setattr(sites, "BUSY_TIMEOUT", timedelta(milliseconds=50))
    release = threading.Event()
    found = _sites(PTN_1111={"busy_source": "a:hangs"})
    source = BusyTimes(resolve=lambda spec: lambda code, start, end: release.wait(30) and [])

    try:
        assert _codes(make_client(db_session, found, Clock(NOW), busy=source)) == [ALWAYS, BERLIN]
    finally:
        release.set()


# -- Isolation -------------------------------------------------------------------------------------------------------


def test_a_site_never_sees_or_touches_another_sites_job_on_a_machine_of_the_same_name(db_session, three) -> None:
    found, client = three
    job = _give(client, f"{TOKYO}/m-1", "tokyo-job")

    other = _poll(db_session, found, BERLIN, jobs=[{"id": job, "phase": "exited", "detail": "not mine"}])

    assert other["jobs"] == [] and other["stop"] == [job]
    assert "runner-of-tokyo-job" not in json.dumps(other)
    row = db_session.scalar(sa.select(PartnerAssignment).where(PartnerAssignment.label == "tokyo-job"))
    assert (row.agent_phase, row.agent_detail, row.agent_seen_at) == (None, None, None)
    [mine] = _poll(db_session, found, TOKYO)["jobs"]
    assert mine["id"] == job and mine["env"] == {"KRATER_JOB_TOKEN": "runner-of-tokyo-job"}


def test_a_site_cant_take_back_or_free_another_sites_machine(db_session, three) -> None:
    found, client = three
    _give(client, f"{TOKYO}/m-1", "tokyo-job")
    _poll(db_session, found, TOKYO)

    _poll(db_session, found, BERLIN, available=False)

    machines = {m.name: m.available for m in db_session.scalars(sa.select(PartnerMachine))}
    assert machines == {f"{TOKYO}/m-1": True, f"{ALWAYS}/m-1": True, f"{BERLIN}/m-1": False}
    assert _codes(client) == [ALWAYS]  # Tokyo's only GPU is still held


# -- Mixed machines --------------------------------------------------------------------------------------------------


def test_offers_and_rates_follow_each_machines_own_gpu(db_session, three) -> None:
    found, client = three
    price(db_session, NOW - timedelta(hours=1), "A100", 900_000)
    _poll(db_session, found, ALWAYS, machine="big", gpu="NVIDIA A100-SXM4-80GB", gpus=4, memory=81_920, cuda="12.8")
    _poll(db_session, found, ALWAYS, machine="old", gpus=2, cuda="11.8", disk_free_gb=20)

    def names(**query):
        return sorted(o.machine_id for o in client.search_offers(OfferQuery(rental_type="bid", **query)))

    big = db_session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == "big"))
    price(db_session, NOW - timedelta(hours=1), big.gpu_name, 1_000_000)
    assert names(min_gpu_ram_gb=48) == [f"{ALWAYS}/big"]
    assert names(num_gpus=2) == [f"{ALWAYS}/big", f"{ALWAYS}/old"]
    assert names(num_gpus=2, disk_gb=100) == [f"{ALWAYS}/big"]
    assert names(min_cuda=12.6) == [f"{ALWAYS}/big"]
    assert f"{ALWAYS}/old" not in names(min_cuda=12.0)
    assert names(gpu_names=(big.gpu_name,)) == [f"{ALWAYS}/big"]
    offers = {o.machine_id: o.interruptible_price for o in client.search_offers(OfferQuery(num_gpus=2))}
    assert offers[f"{ALWAYS}/old"] == 2 * client.search_offers(OfferQuery())[0].interruptible_price
    assert offers[f"{ALWAYS}/big"] > offers[f"{ALWAYS}/old"]


def test_a_model_with_no_price_gets_no_work_and_the_others_do(db_session, three, monkeypatch) -> None:
    found, client = three
    warned = []
    monkeypatch.setattr("krater.partner.client.logger.warning", lambda text, *args: warned.append(text % args))
    _poll(db_session, found, BERLIN, machine="rare", gpu="Rare GPU 9000")

    assert _codes(client) == [TOKYO, ALWAYS, BERLIN]  # their RTX 4090s
    [warning] = warned
    assert BERLIN in warning and "no price history for Rare GPU 9000" in warning
