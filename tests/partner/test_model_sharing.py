"""The machines of a site pass models on to each other: who gets a file from whom."""

from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from krater.compute import model_layout
from krater.models import ComputeProviderSettings, PartnerFileFetch, PartnerMachine
from krater.partner import model_sharing
from tests.compute.test_scheduler import NOW
from tests.partner.support import always_open, own_token, poll

PORT = 21099
SIZE = 20 * 1024**2
MODEL = SimpleNamespace(
    repo="acme/big",
    source="hf:acme/big@" + "c" * 40,
    block_sums=True,
    in_parts=False,
    files=[
        {"name": "model.gguf", "size": SIZE, "sha256": "a" * 64},
        {"name": "config.json", "size": 2, "sha256": None},
    ],
)
FILE = sorted(model_sharing.file_ids(MODEL))[0]


@pytest.fixture(autouse=True)
def on(db_session):
    db_session.add(ComputeProviderSettings(provider="partner", price_multiplier_bp=10_000, share_port=PORT))
    db_session.flush()


@pytest.fixture
def site(db_session):
    sites = always_open()

    def say(n: int, *, now=NOW, files=(), coming=(), idle=(), address=None, **more):
        """Machine `n` polls."""
        share = {
            "port": PORT,
            "cert": f"{n:064x}",
            "key": f"{n + 100:064x}",
            "addresses": [{"address": address or f"10.0.0.{n}", "prefix": 24, "mbps": 1000}],
            "files": list(files),
            "coming": list(coming),
            "idle": list(idle),
        }
        answer = poll(db_session, sites, now, machine=f"m-{n}", shares_models=True, share=share, **more)
        return answer, db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == f"m-{n}")).one()

    return say


def ask(db_session, machine, *, failed=(), now=NOW, model=MODEL, file=FILE, keeps=True):
    asked = {"file": file, "keeps": keeps, "failed": list(failed)}
    said = model_sharing.source(db_session, machine, model, asked, now=now)["from"]
    return said and said["machine"].split("/")[1]


def test_machines_that_ask_at_once_stand_in_a_line(db_session, site) -> None:
    machines = [site(n)[1] for n in range(1, 13)]
    assert [ask(db_session, m) for m in machines] == [None, *(f"m-{n}" for n in range(1, 12))]
    # Asking again changes nothing, and the first is never sent to one behind it.
    assert [ask(db_session, m) for m in machines[:3]] == [None, "m-1", "m-2"]


def test_what_it_is_told_of_the_other_machine(db_session, site) -> None:
    site(1, files=[FILE])
    asked = {"file": FILE, "keeps": True, "failed": []}
    said = model_sharing.source(db_session, site(2)[1], MODEL, asked, now=NOW)["from"]
    ticket = hmac.new(f"{101:064x}".encode(), FILE.encode(), hashlib.sha256).hexdigest()
    assert said["machine"].endswith("/m-1") and said["ticket"] == ticket
    assert (said["address"], said["port"], said["cert"]) == ("10.0.0.1", PORT, f"{1:064x}")


def test_one_that_fails_is_passed_over_and_no_two_wait_for_each_other(db_session, site) -> None:
    one, two, three = (site(n)[1] for n in (1, 2, 3))
    for machine in (one, two, three):
        ask(db_session, machine)
    names = {m.machine_key: m.name for m in (one, two, three)}
    assert ask(db_session, three, failed=[names["m-2"]]) == "m-1"
    assert ask(db_session, two, failed=[names["m-1"]]) is None  # never machine 3, which came later
    assert ask(db_session, one) is None


def test_one_that_lost_its_file_isnt_sent_to_itself_nor_to_one_that_waits_for_it(db_session, site) -> None:
    one = site(1, files=[FILE])[1]  # its last poll: the runner found the file damaged since then, and removed it
    assert ask(db_session, one) is None
    assert ask(db_session, one, keeps=False) == "m-1"  # a job that can't keep files may still get the machine's own

    db_session.execute(sa.delete(PartnerFileFetch))
    assert ask(db_session, site(2)[1]) == "m-1"
    assert ask(db_session, one) is None
    site(3, files=[FILE])
    assert ask(db_session, one) == "m-3"


def test_whole_files_serve_many_and_the_load_is_spread(db_session, site) -> None:
    site(1, files=[FILE])
    site(2, files=[FILE])
    got = [ask(db_session, site(n)[1]) for n in range(3, 7)]
    assert got[:2] == ["m-1", "m-2"] and len(set(got)) == 4


@pytest.mark.parametrize("gone", ["silent", "away", "turned off", "cancelled"])
def test_a_machine_that_is_gone_is_no_source(db_session, site, gone) -> None:
    _, first = site(1, files=[FILE])
    later = NOW + timedelta(minutes=3)
    if gone == "away":
        site(1, now=later, files=[FILE], available=False)
    elif gone == "turned off":
        db_session.get(ComputeProviderSettings, "partner").share_port = None
    elif gone == "cancelled":
        first.token_sha256, first.last_seen_at = None, later
    db_session.flush()
    assert ask(db_session, site(2, now=later)[1], now=later) is None


def test_one_that_stopped_getting_it_is_no_source_and_goes_to_the_end(db_session, site) -> None:
    _, one = site(1)
    ask(db_session, one)
    later = NOW + timedelta(minutes=11)
    site(1, now=later)
    _, two = site(2, now=later)
    assert ask(db_session, two, now=later) is None  # nothing of it is at machine 1
    assert ask(db_session, one, now=later) == "m-2"
    # A long download counts for as long as the agent says that a part is there.
    much = later + timedelta(hours=1)
    site(2, now=much, coming=[FILE])
    assert ask(db_session, site(3, now=much)[1], now=much) == "m-2"


def test_only_public_models_with_sums_are_shared(db_session, site) -> None:
    site(1, files=[FILE, "b" * 64])
    _, two = site(2)
    own = SimpleNamespace(**{**vars(MODEL), "repo": None})
    assert ask(db_session, two, model=own) is None and model_sharing.file_ids(own) == set()
    assert ask(db_session, two, model=SimpleNamespace(**{**vars(MODEL), "block_sums": False})) is None
    assert (
        ask(db_session, two, model=SimpleNamespace(**{**vars(MODEL), "block_sums": False, "in_parts": True})) == "m-1"
    )
    assert ask(db_session, two, file="b" * 64) is None  # another file that machine 1 has
    assert ask(db_session, two, file=["x"]) is None and ask(db_session, two, model=None) is None
    assert ask(db_session, None) is None
    assert ask(db_session, two) == "m-1"


def test_machines_without_a_way_to_each_other(db_session, site) -> None:
    site(1, files=[FILE], address="8.8.4.4")  # a public address only: the port isn't open there
    _, two = site(2)
    assert ask(db_session, two) is None


def test_a_machine_that_keeps_nothing_is_never_a_source(db_session, site) -> None:
    ask(db_session, site(1)[1], keeps=False)
    assert ask(db_session, site(2)[1]) is None


def test_the_agent_hears_the_port_and_its_answers_are_kept(db_session, site) -> None:
    answer, machine = site(1)
    assert answer["share"] == {"port": PORT} and machine.share["addresses"][0]["address"] == "10.0.0.1"
    ask(db_session, machine)
    site(1, files=[FILE])
    assert db_session.scalars(sa.select(PartnerFileFetch)).all() == []  # it has it now
    old = poll(db_session, always_open(), NOW, machine="m-9")  # an agent from before this
    assert old["share"] is None
    db_session.get(ComputeProviderSettings, "partner").share_port = None
    answer, machine = site(1)
    assert answer["share"] is None and machine.share is None


@pytest.mark.parametrize(
    "share",
    [
        5,
        [],
        {},
        {"port": 1},
        {"port": PORT, "cert": "x", "key": "y"},
        {"port": PORT, "cert": "a" * 64, "key": "b" * 64},
    ],
)
def test_a_report_that_makes_no_sense_shares_nothing(db_session, share) -> None:
    assert model_sharing.parse(share) is None
    poll(db_session, always_open(), NOW, machine="m-1", shares_models=True, share=share)


def test_the_sums_of_a_files_blocks() -> None:
    data = bytes(range(256)) * (SIZE // 256) + b"end"
    sums = model_layout.BlockSums()
    for at in range(0, len(data), 3_000_001):
        sums.update(data[at : at + 3_000_001])
    size = model_layout.SUM_BLOCK
    assert sums.finish() == [hashlib.sha256(data[at : at + size]).hexdigest() for at in range(0, len(data), size)]


def test_over_http_a_runner_and_an_agent_ask_with_their_own_tokens(client, db_session, site, monkeypatch) -> None:
    site(1, files=[FILE])
    _, two = site(2)
    asked = {"file": FILE, "keeps": True, "failed": []}
    runner, agents = "krater.web.routers.runner", "krater.web.routers.partner_agent"
    monkeypatch.setattr(f"{runner}._now", lambda: NOW)
    assert client.post("/runner/v1/model/source", json=asked).status_code == 403
    instance = SimpleNamespace(provider="partner", provider_machine_id=two.name, job=SimpleNamespace(model=MODEL))
    monkeypatch.setattr(f"{runner}._instance", lambda request, session: instance)
    assert client.post("/runner/v1/model/source", json=asked).json()["from"]["machine"].endswith("/m-1")
    instance.provider = "vast"  # a rented machine has no site
    assert client.post("/runner/v1/model/source", json=asked).json() == {"from": None}

    monkeypatch.setattr(f"{agents}.current", lambda path: always_open())
    assert client.post("/partner/v1/source", json=asked).status_code == 403
    signed = {"Authorization": f"Bearer {own_token('m-2')}"}
    assert client.post("/partner/v1/source", json=asked, headers=signed).json() == {"from": None}  # no job waits for it
    monkeypatch.setattr(model_sharing, "model_ahead", lambda session, machine, file_id: MODEL)
    monkeypatch.setattr(model_sharing, "AGENT_FRESH", timedelta(days=36500))
    answer = client.post("/partner/v1/source", json=asked, headers=signed)
    assert answer.json()["from"]["machine"].endswith("/m-1") and answer.headers["cache-control"] == "no-store"
    assert client.post("/partner/v1/parts", json=asked).status_code == 403
    assert client.post("/partner/v1/parts", json=asked, headers=signed).status_code == 422  # not stored in parts


def test_only_the_model_that_krater_told_the_machine_to_get_counts_in_advance(db_session, monkeypatch) -> None:
    machine = SimpleNamespace(name="PTN-4821/m-1")
    assert model_sharing.model_ahead(db_session, machine, FILE) is None


# -- One copy for a site -----------------------------------------------------------------------------------------------


def _idle(site, n: int, **more) -> list[str]:
    """What machine `n` is told to delete, when it has the file and no job uses it."""
    return site(n, **{"files": [FILE], "idle": [FILE], **more})[0]["forget_files"]


def test_one_machine_keeps_a_model_that_no_job_uses(db_session, site) -> None:
    assert _idle(site, 1) == []  # the only one
    assert _idle(site, 2) == [FILE]
    # Machine 2 may have deleted it already, so machine 1 can't count on it.
    assert _idle(site, 1) == []
    assert ask(db_session, site(3)[1]) == "m-1"


def test_two_that_poll_after_each_other_dont_both_delete_it(db_session, site) -> None:
    site(1, files=[FILE])  # a job uses it
    site(2, files=[FILE])
    assert [_idle(site, 1), _idle(site, 2)] == [[FILE], []]


def test_an_admin_can_have_two_copies_or_turn_it_off(db_session, site) -> None:
    settings = db_session.get(ComputeProviderSettings, "partner")
    settings.share_copies = 2
    for n in (1, 2):
        assert _idle(site, n) == []
    assert _idle(site, 3) == [FILE]
    settings.share_port = None  # then no machine could get it from another
    assert _idle(site, 3) == []


def test_a_copy_that_the_others_cant_get_doesnt_count(db_session, site) -> None:
    _idle(site, 1)
    later = NOW + timedelta(minutes=3)
    assert _idle(site, 2, now=later) == []  # machine 1 is silent
    site(1, now=later, files=[FILE], available=False)  # the partner uses it
    assert _idle(site, 2, now=later) == []
    site(1, now=later, files=[FILE])
    assert _idle(site, 2, now=later) == [FILE]


def test_a_model_that_jobs_need_stays_everywhere(db_session, site, monkeypatch) -> None:
    _idle(site, 1)
    monkeypatch.setattr(model_sharing, "_wanted", lambda session, machine, now: {FILE})
    assert _idle(site, 2) == []


def test_a_copy_that_went_since_the_poll_began_doesnt_count(db_session, site, monkeypatch) -> None:
    """Another machine's poll commits its deletion after this one read the machines, as `models_ahead` does."""
    _, one = site(1, files=[FILE])
    kept_in_session = one.share

    def deleted_meanwhile(session, machine, now):
        changed = sa.update(PartnerMachine).where(PartnerMachine.id == one.id).values(share={**one.share, "files": []})
        session.execute(changed.execution_options(synchronize_session=False))
        assert one.share == kept_in_session  # what this session still believes
        return set()

    monkeypatch.setattr(model_sharing, "_wanted", deleted_meanwhile)
    assert _idle(site, 2) == []


def test_a_host_that_polls_as_two_machines_has_one_copy(db_session, site) -> None:
    _, one = site(1, files=[FILE])
    _, two = site(2, files=[FILE])
    two.share = {**two.share, "cert": one.share["cert"]}
    db_session.get(ComputeProviderSettings, "partner").share_copies = 2
    db_session.flush()
    assert _idle(site, 3) == []
    site(2, files=[FILE])  # a host of its own after all
    assert _idle(site, 3) == [FILE]


def test_a_machine_that_began_sharing_since_it_was_read_is_counted(db_session, site) -> None:
    """Issue 341: another machine's poll commits its `share` after this session loaded that machine without one."""
    _, one = site(1, files=[FILE])
    one_id = one.id
    db_session.execute(
        sa.update(PartnerMachine)
        .where(PartnerMachine.id == one_id)
        .values(share=None)
        .execution_options(synchronize_session=False)
    )
    db_session.expire_all()
    loaded = db_session.get(PartnerMachine, one_id)
    assert loaded.share is None  # what this session now holds
    db_session.execute(
        sa.update(PartnerMachine)
        .where(PartnerMachine.id == one_id)
        .values(share={"files": [FILE], "addresses": []})
        .execution_options(synchronize_session=False)
    )
    assert loaded.share is None  # still, as in the poll that failed

    have, say = model_sharing.machines_with(db_session, MODEL)

    assert loaded.name in say
    assert loaded.name in have
