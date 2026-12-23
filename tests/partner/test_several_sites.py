"""Several partners at once: what one site has, says or gets wrong never reaches another (`krater.partner`)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.models import PartnerAssignment, PartnerMachine
from krater.partner import agent, sites
from krater.partner.sites import BusyTimes, Sites
from krater.providers import Launch
from krater.providers.types import OfferQuery
from krater.services.errors import NotAllowed
from tests.partner.support import STORE, Clock, give_token, make_client, own_token, price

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
    if found.for_token(_token(code)) is not None:
        give_token(db_session, found, body, now, _token(code))
    return agent.poll(db_session, found, own_token(machine, _token(code)), body, store=STORE, now=now)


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
        {"windows": 1},
        {"windows": True},
        {"windows": 0},
        {"blackouts": 5},
        {"blackouts": {"start": "2026-10-13T11:00:00+00:00"}},
        {"blackouts": [{"start": "0001-01-01T00:00:00+01:00", "end": "2026-10-13T11:00:00+00:00"}]},
        {"timezone": "America"},  # a folder of zones, not a zone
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


def test_a_blackout_until_further_notice_closes_its_site_for_good() -> None:
    blackout = {"start": "2026-10-13T11:00:00+00:00", "end": "9999-12-31T23:59:00-05:00"}
    site = _sites(PTN_2222={"blackouts": [blackout]}).get(ALWAYS)

    assert site.open_until(NOW - timedelta(hours=2)) == NOW - timedelta(hours=1)
    assert site.open_until(NOW) is None and site.open_until(NOW + timedelta(days=3650)) is None


def test_an_unforeseen_error_in_an_entry_affects_only_its_own_site(monkeypatch) -> None:
    read, last = sites._site, _last()

    def broken(raw, index):
        if raw["code"] == ALWAYS:
            raise RuntimeError(f"holds {raw['token_sha256']}")
        return read(raw, index)

    logged = []
    monkeypatch.setattr(sites, "_site", broken)
    monkeypatch.setattr(sites.logger, "error", lambda text, *args: logged.append(text % args))

    assert [site.code for site in sites.parse_each({"sites": _entries()}, Sites()).sites] == [TOKYO, BERLIN]
    assert sites.parse_each({"sites": _entries()}, last).get(ALWAYS) == last.get(ALWAYS)
    # The log names the site and the kind of error, never what the entry holds.
    assert _entries()[1]["token_sha256"] not in "".join(logged)
    assert ALWAYS in logged[0] and "RuntimeError" in logged[0]


def _last() -> Sites:
    """The three sites as they were used so far."""
    return sites.parse({"sites": _entries()})


@pytest.mark.parametrize("copy_first", [True, False])
def test_a_copied_token_stays_with_the_site_that_had_it(copy_first: bool) -> None:
    tokyo, always, berlin = _entries()
    berlin["token_sha256"] = tokyo["token_sha256"]
    data = {"sites": [berlin, always, tokyo] if copy_first else [tokyo, always, berlin]}

    # A new site was given Tokyo's token by mistake: it isn't live, and Tokyo's agents still speak for Tokyo.
    new = sites.parse_each(data, sites.parse({"sites": _entries()[:2]}))
    assert new.for_token(_token(TOKYO)).code == TOKYO and new.get(BERLIN) is None
    assert new.for_token(_token(ALWAYS)).code == ALWAYS

    # A site that ran before keeps its last good entry, as with any other wrong entry.
    running = sites.parse_each(data, _last())
    assert running.for_token(_token(TOKYO)).code == TOKYO
    assert running.for_token(_token(BERLIN)).code == BERLIN


@pytest.mark.parametrize("copy_first", [True, False])
def test_a_token_listed_twice_belongs_to_neither_when_krater_cant_tell_whose_it_is(copy_first: bool) -> None:
    tokyo, always, berlin = _entries()
    berlin["token_sha256"] = tokyo["token_sha256"]

    found = sites.parse_each({"sites": [berlin, always, tokyo] if copy_first else [tokyo, always, berlin]}, Sites())

    assert found.for_token(_token(TOKYO)) is None
    assert [site.code for site in found.sites] == [ALWAYS]


@pytest.mark.parametrize("copy_first", [True, False])
def test_a_code_listed_twice_stays_with_the_entry_that_has_its_token(copy_first: bool) -> None:
    tokyo, always, berlin = _entries()
    copy = {**always, "code": TOKYO, "token_sha256": hashlib.sha256(b"new").hexdigest()}
    data = {"sites": [copy, tokyo, berlin] if copy_first else [tokyo, copy, berlin]}

    running = sites.parse_each(data, _last())
    assert running.get(TOKYO) == _last().get(TOKYO) and running.for_token("new") is None
    assert [site.code for site in sites.parse_each(data, Sites()).sites] == [BERLIN]


def test_the_same_site_listed_twice_keeps_its_last_good_entry() -> None:
    tokyo = _entries()[0]
    data = {"sites": [{**tokyo, "windows": []}, {**tokyo, "timezone": "UTC"}]}

    assert sites.parse_each(data, _last()).sites == (_last().get(TOKYO),)


@pytest.mark.parametrize("ended_first", [True, False])
def test_an_ended_entry_ends_its_site_also_when_it_is_listed_twice(ended_first: bool) -> None:
    tokyo = _entries()[0]
    ended = {**tokyo, "ended": True}
    data = {"sites": [ended, tokyo] if ended_first else [tokyo, ended]}

    for last in (_last(), Sites()):
        found = sites.parse_each(data, last)
        assert found.for_token(_token(TOKYO)) is None and TOKYO in found.codes


def test_an_ended_sites_token_never_becomes_another_sites() -> None:
    tokyo, always, berlin = _entries()
    tokyo["ended"], berlin["token_sha256"] = True, tokyo["token_sha256"]

    for last in (sites.parse({"sites": _entries()[:2]}), Sites()):
        found = sites.parse_each({"sites": [berlin, always, tokyo]}, last)
        assert found.for_token(_token(TOKYO)) is None
        assert found.for_token(_token(ALWAYS)).code == ALWAYS


@pytest.mark.parametrize("order", [1, -1])
def test_a_wrong_entrys_token_isnt_free_for_another_site(order: int) -> None:
    tokyo, always, berlin = _entries()
    tokyo["timezone"], always["token_sha256"] = "Nowhere/Here", tokyo["token_sha256"]
    data = {"sites": [tokyo, always, berlin][::order]}

    fresh = sites.parse_each(data, Sites())  # after a restart
    assert fresh.for_token(_token(TOKYO)) is None
    assert [site.code for site in fresh.sites] == [BERLIN]

    running = sites.parse_each(data, _last())
    assert running.for_token(_token(TOKYO)).code == TOKYO and running.for_token(_token(ALWAYS)).code == ALWAYS


@pytest.mark.parametrize("order", [1, -1])
def test_a_new_token_in_a_wrong_entry_and_a_right_one_belongs_to_neither(order: int) -> None:
    tokyo, always, berlin = _entries()
    tokyo["token_sha256"] = always["token_sha256"] = hashlib.sha256(b"new").hexdigest()
    tokyo["timezone"] = "Nowhere/Here"
    data = {"sites": [tokyo, always, berlin][::order]}

    assert [site.code for site in sites.parse_each(data, Sites()).sites] == [BERLIN]
    running = sites.parse_each(data, _last())
    assert running.for_token("new") is None
    assert running.for_token(_token(TOKYO)).code == TOKYO and running.for_token(_token(ALWAYS)).code == ALWAYS


@pytest.mark.parametrize("order", [1, -1])
def test_an_ended_sites_token_stays_dead_when_its_entry_is_wrong(order: int) -> None:
    tokyo, always, berlin = _entries()
    tokyo["ended"], tokyo["timezone"], always["token_sha256"] = True, "Nowhere/Here", tokyo["token_sha256"]
    data = {"sites": [tokyo, always, berlin][::order]}

    for last in (Sites(), _last()):
        found = sites.parse_each(data, last)
        assert found.for_token(_token(TOKYO)) is None
        assert TOKYO in found.codes and found.get(TOKYO).ended  # its code is never given out again
        assert found.for_token(_token(BERLIN)).code == BERLIN
    assert found.for_token(_token(ALWAYS)).code == ALWAYS


def test_a_code_listed_twice_with_one_wrong_entry_is_not_live_without_a_last_good_one() -> None:
    tokyo, _, berlin = _entries()
    data = {"sites": [tokyo, {**tokyo, "timezone": "Nowhere/Here"}, berlin]}

    assert [site.code for site in sites.parse_each(data, Sites()).sites] == [BERLIN]
    assert sites.parse_each(data, _last()).get(TOKYO) == _last().get(TOKYO)


def test_a_file_that_isnt_text_keeps_the_last_good_one(tmp_path, monkeypatch) -> None:
    path = tmp_path / "sites.json"
    path.write_text(json.dumps({"sites": _entries()}))
    good = sites.current(str(path))
    path.write_bytes(b"\xff\xfe\x00")
    monkeypatch.setattr(sites, "_loaded", (str(path), -2.0, good))  # as if its time had changed

    assert sites.current(str(path)) is good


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


class Source:
    """A busy source that hangs (while `hang`), and counts its calls."""

    def __init__(self, answer=(), hang=True) -> None:
        self.answer, self.hang, self.calls = list(answer), hang, 0
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, code, start, end):
        self.calls += 1
        self.entered.set()
        if self.hang:
            self.release.wait(30)
        return self.answer


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(sites, "BUSY_TIMEOUT", timedelta(milliseconds=50))
    monkeypatch.setattr(sites.logger, "error", lambda *args: None)


def _asks(found_source: Source) -> tuple[sites.Site, BusyTimes]:
    return _sites(PTN_1111={"busy_source": "a:b"}).get(TOKYO), BusyTimes(resolve=lambda spec: found_source)


def test_a_hanging_busy_source_gets_one_thread_however_many_ask(quick) -> None:
    hangs = Source()
    site, source = _asks(hangs)
    answers = []
    callers = [threading.Thread(target=lambda: answers.append(source.get(site, NOW))) for _ in range(10)]
    try:
        for caller in callers:
            caller.start()
        for caller in callers:
            caller.join(10)
        assert answers == [([], False)] * 10  # unknown: nothing new starts there
        assert hangs.calls == 1
    finally:
        hangs.release.set()


def test_a_source_that_never_returns_gets_only_a_few_threads_and_its_answer_goes_stale(quick, monkeypatch) -> None:
    logged = []
    monkeypatch.setattr(sites.logger, "error", lambda text, *args: logged.append(text % args))
    busy = Source([(NOW, NOW + timedelta(hours=1))], hang=False)
    site, source = _asks(busy)
    assert source.get(site, NOW) == (busy.answer, True)
    busy.hang = True
    try:
        assert source.get(site, NOW + sites.BUSY_CACHE) == (busy.answer, True)  # young enough
        for n in range(1, 11):
            # What it said last still holds for running jobs, but it's no longer known: nothing new starts.
            assert source.get(site, NOW + sites.BUSY_STALE + n * sites.BUSY_CACHE) == (busy.answer, False)
        assert busy.calls == 1 + sites.MAX_ASKS
        assert len(logged) == 11  # once each time it was due
    finally:
        busy.release.set()


def test_a_source_that_hung_for_a_while_answers_again_without_a_restart(quick) -> None:
    busy = Source([(NOW, NOW + timedelta(hours=1))])
    site, source = _asks(busy)
    try:
        assert source.get(site, NOW) == ([], False)
        busy.hang = False  # the first call still hangs; a new one answers
        assert source.get(site, NOW + sites.BUSY_CACHE) == (busy.answer, True)
    finally:
        busy.release.set()


def test_a_few_callers_wait_for_a_first_answer_and_the_rest_go_on(monkeypatch) -> None:
    monkeypatch.setattr(sites, "MAX_WAITING", 2)
    busy = Source([(NOW, NOW + timedelta(hours=1))])
    site, source = _asks(busy)
    answers = []
    callers = [threading.Thread(target=lambda: answers.append(source.get(site, NOW))) for _ in range(8)]
    for caller in callers:
        caller.start()
    deadline = time.monotonic() + 10
    while len(answers) < 5 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert answers == [([], False)] * 5
    busy.release.set()
    for caller in callers:
        caller.join(10)

    assert answers[5:] == [(busy.answer, True)] * 3 and busy.calls == 1


def test_a_corrected_busy_source_is_asked_at_once() -> None:
    def fails(code, start, end):
        raise RuntimeError("wrong module")

    source = BusyTimes(resolve={"a:wrong": fails, "a:right": Source(hang=False)}.__getitem__)

    assert source.get(_sites(PTN_1111={"busy_source": "a:wrong"}).get(TOKYO), NOW) == ([], False)
    assert source.get(_sites(PTN_1111={"busy_source": "a:right"}).get(TOKYO), NOW) == ([], True)


def test_a_source_that_exits_is_a_failure_that_is_logged_and_not_tried_again_at_once(monkeypatch) -> None:
    calls, logged = [], []

    def exits(code, start, end):
        calls.append(code)
        raise SystemExit(1)

    monkeypatch.setattr(sites.logger, "exception", lambda text, *args: logged.append(text % args))
    site, source = _asks(exits)

    assert [source.get(site, NOW), source.get(site, NOW)] == [([], False)] * 2
    assert len(calls) == len(logged) == 1


def test_a_busy_time_until_further_notice_isnt_a_failure() -> None:
    span = (datetime.fromisoformat("2026-10-13T11:00:00-05:00"), datetime.fromisoformat("9999-12-31T23:59:00-05:00"))
    site, source = _asks(Source([span], hang=False))

    [(start, end)], known = source.get(site, NOW)

    assert known and start == span[0] and end.year == 9999


def test_while_a_sites_busy_times_are_unknown_its_agents_stop_time_is_near_but_not_now(db_session, monkeypatch) -> None:
    found = _sites(PTN_2222={"busy_source": "a:b"})
    busy = Source([(NOW + timedelta(hours=2), NOW + timedelta(hours=3))], hang=False)
    failing = BusyTimes(resolve={}.__getitem__)  # no such module

    monkeypatch.setattr(agent, "_busy", failing)
    # Running jobs go on, since each poll moves it on; without Krater they stop soon.
    assert _poll(db_session, found, ALWAYS)["stop_by"] == (NOW + agent.UNKNOWN_STOP).isoformat()
    late = NOW + timedelta(minutes=5)
    assert _poll(db_session, found, ALWAYS, now=late)["stop_by"] == (late + agent.UNKNOWN_STOP).isoformat()

    monkeypatch.setattr(agent, "_busy", BusyTimes(resolve=lambda spec: busy))
    assert _poll(db_session, found, ALWAYS)["stop_by"] == (NOW + timedelta(hours=2)).isoformat()


def test_while_a_busy_source_is_asked_others_get_its_last_answer_at_once() -> None:
    entered, release = threading.Event(), threading.Event()
    old, new = [(NOW, NOW + timedelta(hours=1))], [(NOW, NOW + timedelta(hours=2))]
    state = {"slow": False}

    def busy(code, start, end):
        if not state["slow"]:
            return old
        entered.set()
        release.wait(10)
        return new

    site = _sites(PTN_1111={"busy_source": "a:busy"}).get(TOKYO)
    source = BusyTimes(resolve=lambda spec: busy)
    assert source.get(site, NOW) == (old, True)
    state["slow"], later, answers = True, NOW + sites.BUSY_CACHE, []
    asking = threading.Thread(target=lambda: answers.append(source.get(site, later)))
    asking.start()
    try:
        assert entered.wait(10)
        assert source.get(site, later) == (old, True)
    finally:
        release.set()
    asking.join(10)
    assert answers == [(new, True)]


def test_an_answer_after_the_time_limit_is_used_from_then_on(monkeypatch) -> None:
    monkeypatch.setattr(sites, "BUSY_TIMEOUT", timedelta(milliseconds=20))
    release = threading.Event()
    span = [(NOW, NOW + timedelta(hours=1))]
    site = _sites(PTN_1111={"busy_source": "a:late"}).get(TOKYO)
    source = BusyTimes(resolve=lambda spec: lambda code, start, end: release.wait(10) and span)

    assert source.get(site, NOW) == ([], False)
    release.set()
    for thread in threading.enumerate():
        if thread.name == "krater-partner-busy":
            thread.join(10)
    assert source.get(site, NOW) == (span, True)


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
