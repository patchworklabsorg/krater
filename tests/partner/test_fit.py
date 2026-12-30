"""How many machines can run a job, before it is queued (`krater.partner.fit`)."""

from __future__ import annotations

import itertools
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from krater.models import PartnerAssignment, PartnerMachine
from krater.partner import fit, loans
from krater.partner.sites import BusyTimes, parse
from krater.providers.types import OfferQuery
from tests.partner.support import CODE, Clock, make_client, make_sites, site_entry

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
OTHER = "PTN-9034"
JOB = OfferQuery(
    gpu_names=("RTX 3090",), num_gpus=2, disk_gb=64, project_id="p", sif_sha256="a" * 64, sif_bytes=1 << 30
)
_labels = itertools.count(1)


def _machine(session, key: str, *, room: int | None = 500, site: str = CODE, **more) -> PartnerMachine:
    """A machine where a job may have `room` GB of disk, beside its image of 1 GB."""
    fields = dict(gpu_name="RTX 3090", num_gpus=2, gpu_ram_mb=24_576, cuda="12.8", available=True)
    fields |= dict(token_sha256=f"{site}{key}".ljust(64, "0"), first_seen_at=NOW, last_seen_at=NOW)
    if room is not None:
        fields["disk"] = {
            "free_gb": room + 1,
            "shared_gb": 0,
            "shared_left_gb": {},
            "projects_here": [],
            "images_in_use": [],
        }
    machine = PartnerMachine(site_code=site, machine_key=key, **(fields | more))
    session.add(machine)
    session.flush()
    return machine


def _work(session, machine: PartnerMachine, gpus: list[int], **more) -> None:
    fields = dict(label=f"job-{next(_labels)}", disk_gb=10, launch={}, created_at=NOW, agent_seen_at=NOW)
    session.add(PartnerAssignment(machine_id=machine.id, gpu_indexes=gpus, **(fields | more)))
    session.flush()


def _check(session, query=JOB, sites=None, **more) -> fit.Fit | None:
    more = {"least_disk_gb": 8, "now": NOW, "busy": BusyTimes()} | more
    return fit.check(session, sites or make_sites(), query, **more)


def _incident(session) -> None:
    for n in range(10):
        _machine(session, f"m-{n}")
    _machine(session, "small-1", room=50)
    _machine(session, "small-2", room=55)
    _machine(session, "away", last_seen_at=NOW - timedelta(hours=1))


def test_twelve_machines_where_ten_fit(db_session) -> None:
    _incident(db_session)
    said = _check(db_session, machines=12)

    assert said.short and said.possible == 10
    assert (
        said.warning
        == said.text
        == (
            "10 machines can take this job now, but it needs 12. 2 more have too little free disk for 64 GB. "
            "1 is offline. As it is, at most 10 machines can run it, so it can't start. With 48 GB of disk, 12 could."
        )
    )
    assert not _check(db_session, replace(JOB, disk_gb=48), machines=12).short  # it holds
    assert "small-1" not in str(said.as_json()) + said.text and CODE not in str(said.as_json())
    assert said.names["disk"] == (f"{CODE}/small-1", f"{CODE}/small-2")


def test_a_smaller_disk_must_hold_the_jobs_files(db_session) -> None:
    _incident(db_session)
    assert _check(db_session, machines=12, least_disk_gb=50).smaller_disk_gb == 50  # the largest that both have
    said = _check(db_session, machines=12, least_disk_gb=51)
    assert said.smaller_disk_gb is None and "With" not in said.text  # 11 machines would be no help


def test_a_machine_that_had_no_room_lately_is_no_reason_to_suggest_a_disk(db_session) -> None:
    machine = _machine(db_session, "m-1")
    full = {"agent_phase": "interrupted", "agent_detail": "the machine's disk is almost full", "released_at": NOW}
    _work(db_session, machine, [0], disk_gb=64, **full)
    said = _check(db_session)
    assert said.counts["disk"] == 1 and said.short and said.smaller_disk_gb is None


def test_one_job_needs_no_other_disk_when_a_machine_is_free(db_session) -> None:
    _incident(db_session)
    said = _check(db_session)
    assert not said.short and said.warning is None and said.smaller_disk_gb is None
    assert said.text.startswith("10 machines can take this job now. 2 more have too little free disk for 64 GB.")


def test_busy_isnt_never(db_session) -> None:
    busy = _machine(db_session, "m-1")
    _work(db_session, busy, [0])
    said = _check(db_session)
    assert not said.short and said.text == "No machine is free for it now. 1 is busy now and can take it later."

    said = _check(db_session, replace(JOB, gpu_names=("H100",)))
    assert said.short and said.text == (
        "No machine is free for it now. 1 doesn't have the GPUs that it asks for. As it is, no machine can run it."
    )


def test_a_disk_that_another_job_has_is_for_later(db_session) -> None:
    shared = _machine(db_session, "m-1", num_gpus=4, room=50)
    _work(db_session, shared, [0], disk_gb=400)
    said = _check(db_session)
    assert not said.short and (said.counts["busy"], said.counts["disk"]) == (1, 0)
    assert said.text.endswith("1 is busy now and can take it later. With 48 GB of disk, 1 could.")

    db_session.query(PartnerAssignment).delete()
    assert _check(db_session).short  # nothing runs there, and it still has no more


@pytest.mark.parametrize(
    ("fields", "single", "cluster"),
    [
        ({}, "ready", "ready"),
        ({"available": False}, "resting", "resting"),
        ({"last_seen_at": NOW - timedelta(minutes=3)}, "offline", "offline"),
        ({"cuda": "11.8"}, "unsuited", "unsuited"),
        ({"num_gpus": 1}, "unsuited", "unsuited"),
        ({"cluster_benched_at": NOW}, "ready", "closed"),
        ({"loan": loans.HOME, "lend_kind": loans.IDLE}, "busy", "busy"),
        ({"loan": loans.HOME, "lend_kind": loans.FORCED}, "resting", "resting"),
        ({"disk": None, "disk_free_gb": 0}, "closed", "closed"),
        ({"disk": None, "disk_free_gb": 30}, "disk", "disk"),
        ({"disk": None, "disk_free_gb": None}, "ready", "ready"),
    ],
)
def test_each_machine_has_one_reason(db_session, fields, single, cluster) -> None:
    _machine(db_session, "m-1", **fields)
    query = replace(JOB, min_cuda=12.0)
    assert {k for k, n in _check(db_session, query).counts.items() if n} == {single}
    assert {k for k, n in _check(db_session, query, machines=2).counts.items() if n} == {cluster}


def test_a_machine_where_a_job_just_failed_is_for_later(db_session) -> None:
    machine = _machine(db_session, "m-1")
    said = _check(db_session, failed_on={machine.name})
    assert said.counts["resting"] == 1 and not said.short


def test_nothing_is_said_without_a_known_machine(db_session) -> None:
    assert _check(db_session) is None
    _machine(db_session, "gone", last_seen_at=NOW - timedelta(days=8))
    _machine(db_session, "asks", token_sha256=None)
    _machine(db_session, "elsewhere", site=OTHER)
    assert _check(db_session) is None


def test_closed_hours_are_for_later(db_session) -> None:
    _machine(db_session, "m-1", last_seen_at=NOW + timedelta(hours=12))
    said = _check(db_session, now=NOW + timedelta(hours=12))
    assert not said.short and said.counts["resting"] == 1


def _two_sites():
    return parse({"sites": [site_entry(), site_entry(code=OTHER, token_sha256="b" * 64)]})


def test_a_job_on_several_machines_counts_one_site(db_session) -> None:
    for n in range(6):
        _machine(db_session, f"m-{n}")
        _machine(db_session, f"m-{n}", site=OTHER)
    said = _check(db_session, sites=_two_sites(), machines=8)
    assert said.short and said.counts["ready"] == 6
    assert _check(db_session, sites=_two_sites()).counts["ready"] == 12


def test_a_sweep_counts_the_places_on_each_machine(db_session) -> None:
    one = replace(JOB, num_gpus=1)
    _machine(db_session, "m-1", num_gpus=4)  # disk for more, GPUs for 4
    _machine(db_session, "m-2", num_gpus=4, room=150)  # disk for 2
    said = _check(db_session, one, jobs=20)
    assert said.at_once == 6 and "Of the 20 jobs, 6 can run at once now." in said.text
    assert _check(db_session, one, jobs=3).at_once == 3
    assert _check(db_session, one, jobs=20, most_at_once=2).as_json()["jobs_at_once"] == 2
    assert _check(db_session, machines=2, jobs=5).at_once == 1  # one cluster at a time


def test_it_agrees_with_the_searches_of_the_scheduler(db_session) -> None:
    """Whatever is on the machines: those that can take the job now are the ones that the scheduler finds, those short
    of disk are the ones that a waiting job's reason counts, and a suggested disk does what it says."""
    dice, sites, clock = random.Random(7), _two_sites(), Clock(NOW)
    client = make_client(db_session, sites, clock)
    suggested = 0
    for round_ in range(40):
        db_session.query(PartnerAssignment).delete()
        db_session.query(PartnerMachine).delete()
        for n in range(dice.randint(1, 9)):
            old = dice.random() < 0.3
            machine = _machine(
                db_session,
                f"r{round_}-{n}",
                site=dice.choice([CODE, OTHER]),
                room=None if old else dice.randint(0, 200),
                num_gpus=dice.choice([1, 2, 4]),
                disk_free_gb=dice.choice([0, 20, 40, 300]) if old else None,
                available=dice.random() < 0.9,
                last_seen_at=NOW - timedelta(minutes=dice.choice([0, 0, 0, 5])),
                cluster_benched_at=NOW if dice.random() < 0.1 else None,
            )
            for gpu in range(machine.num_gpus):
                if dice.random() < 0.2:
                    _work(db_session, machine, [gpu], agent_seen_at=dice.choice([None, NOW]))
        query = replace(JOB, num_gpus=dice.choice([1, 2]), disk_gb=dice.choice([32, 64, 128]))

        said = _check(db_session, query, sites)
        assert set(said.names["ready"]) == {offer.machine_id for offer in client.search_offers(query)}
        lacks = client.without_room(query, cluster=False)
        idle = said.counts["disk"] + said.counts["closed"]
        assert idle <= lacks.full + lacks.closed <= idle + said.counts["busy"]  # busy: other jobs have the disk
        assert sum(said.counts.values()) == db_session.query(PartnerMachine).count()
        if said.smaller_disk_gb is not None:
            suggested += 1
            again = client.search_offers(replace(query, disk_gb=said.smaller_disk_gb))
            assert len(again) == said.with_smaller > said.counts["ready"]

        need = dice.randint(2, 4)
        said = _check(db_session, query, sites, machines=need)
        free: dict[str, set[str]] = {CODE: set(), OTHER: set()}
        for each in client.cluster_machines(query):
            if not (each.labels or each.clearing):
                free[each.site].add(each.offer.machine_id)
        assert set(said.names["ready"]) in free.values()
        assert (said.counts["ready"] >= need) == any(len(names) >= need for names in free.values())
        if said.smaller_disk_gb is not None:
            suggested += 1
            assert (
                _check(db_session, replace(query, disk_gb=said.smaller_disk_gb), sites, machines=need).possible >= need
            )
    assert suggested > 5
