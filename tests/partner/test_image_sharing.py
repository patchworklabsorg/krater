"""The machines of a site pass job images on to each other, and only a machine that may have an image gets a ticket."""

from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute.sif import Sif
from krater.models import ComputeProviderSettings, PartnerAssignment, PartnerFileFetch, PartnerMachine
from krater.partner import agent, images_ahead, loans, model_sharing
from tests.compute.test_scheduler import NOW
from tests.partner import test_model_sharing
from tests.partner.support import always_open, make_sites, own_token

on, site = test_model_sharing.on, test_model_sharing.site
IMAGE = Sif(key="images/private.sif", sha256="ab" * 32, bytes=5 << 30)
OTHER = "cd" * 32
FILE = model_sharing.image_id(IMAGE.sha256)


def ask(db_session, n: int, *, failed=(), now=NOW, image: object = IMAGE.sha256, sites=None):
    body = {"image": image, "failed": list(failed)}
    said = agent.source(db_session, sites or always_open(), own_token(f"m-{n}"), body, now=now)["from"]
    return said and said["machine"].split("/")[1]


@pytest.fixture
def starts(db_session, site):
    """Machine `n` has a job with the image, which it heard of and hasn't started."""

    def give(n: int, **more) -> PartnerAssignment:
        _, machine = site(n, images=[])
        row = PartnerAssignment(
            machine_id=machine.id, label=f"job-{n}", gpu_indexes=[0], disk_gb=10, created_at=NOW,
            launch={"sif_key": IMAGE.key, "sif_sha256": IMAGE.sha256, "sif_bytes": IMAGE.bytes},
            **{"delivered_at": NOW, "agent_phase": "starting", "agent_seen_at": NOW, **more},
        )  # fmt: skip
        db_session.add(row)
        db_session.flush()
        return row

    return give


def test_the_id_is_the_agents_and_no_models() -> None:
    assert FILE == hashlib.sha256(b"image/" + b"ab" * 32).hexdigest() != IMAGE.sha256


def test_a_clusters_machines_that_start_at_once_stand_in_a_line(db_session, starts) -> None:
    for n in range(1, 7):
        starts(n)
    assert [ask(db_session, n) for n in range(1, 7)] == [None, "m-1", "m-2", "m-3", "m-4", "m-5"]
    assert ask(db_session, 3, failed=["PTN-4821/m-2"]) == "m-1"
    assert ask(db_session, 2, failed=["PTN-4821/m-1"]) is None  # storage, never one that came later


def test_one_that_has_it_gives_it_with_a_ticket_for_this_image_only(db_session, site, starts) -> None:
    site(1, files=[FILE], images=[IMAGE.sha256])
    starts(2)
    body = {"image": IMAGE.sha256, "failed": []}
    said = agent.source(db_session, always_open(), own_token("m-2"), body, now=NOW)["from"]
    assert said["ticket"] == hmac.new(f"{101:064x}".encode(), FILE.encode(), hashlib.sha256).hexdigest()
    assert (said["address"], said["cert"]) == ("10.0.0.1", f"{1:064x}")
    site(2, files=[FILE], images=[IMAGE.sha256])
    assert db_session.scalars(sa.select(PartnerFileFetch)).all() == []  # it is whole there now


def test_a_machine_without_a_right_to_the_image_gets_no_ticket(db_session, site, starts) -> None:
    site(1, files=[FILE, model_sharing.image_id(OTHER)], images=[IMAGE.sha256, OTHER])
    site(2, images=[])
    assert ask(db_session, 2) is None  # no job
    assert db_session.scalars(sa.select(PartnerFileFetch)).all() == []
    starts(3)
    assert ask(db_session, 3) == "m-1"
    assert ask(db_session, 3, image=OTHER) is None  # its job has another image
    for odd in (["x"], 5, "", "../x"):
        assert ask(db_session, 3, image=odd) is None
    asked = {"file": FILE, "keeps": True, "failed": []}  # an image is no file of a model
    assert agent.source(db_session, always_open(), own_token("m-3"), asked, now=NOW) == {"from": None}


@pytest.mark.parametrize("why", ["ended", "running", "interrupted", "not told", "silent", "away", "closed"])
def test_the_right_ends_when_storage_would_give_no_link_either(db_session, site, starts, why) -> None:
    site(1, files=[FILE], images=[IMAGE.sha256])
    row, now, sites = starts(2), NOW, None
    assert ask(db_session, 2) == "m-1"
    if why == "ended":
        row.ended_at = NOW
    elif why == "running":
        row.running_at = NOW
    elif why == "interrupted":
        row.agent_phase = "interrupted"
    elif why == "not told":
        row.delivered_at = None
    elif why == "silent":
        now = NOW + timedelta(minutes=3)
        site(1, now=now, files=[FILE], images=[IMAGE.sha256])
    elif why == "away":
        row.machine.available = False
    else:
        sites = make_sites(windows=[])
    db_session.flush()
    assert ask(db_session, 2, now=now, sites=sites) is None


def test_one_that_gets_it_in_advance_may_have_it_as_long_as_that_goes_on(db_session, site, monkeypatch) -> None:
    site(1, files=[FILE], images=[IMAGE.sha256])
    _, two = site(2, images=[])
    site(3, images=[])
    chosen = {two.name}
    monkeypatch.setattr(
        images_ahead, "for_machine", lambda session, machine, now: [IMAGE] if machine.name in chosen else []
    )
    assert ask(db_session, 2) == "m-1" and ask(db_session, 3) is None
    two.lend_kind = loans.ADMIN
    db_session.flush()
    assert ask(db_session, 2) is None
    two.lend_kind = None
    chosen.clear()
    assert ask(db_session, 2) is None


def test_off_without_a_port_and_older_agents_are_no_source(db_session, site, starts) -> None:
    site(1, images=[IMAGE.sha256])  # from before images were shared: it has it, and can't give it
    starts(2)
    assert ask(db_session, 2) is None
    site(1, files=[FILE], images=[IMAGE.sha256])
    assert ask(db_session, 2) == "m-1"
    db_session.get(ComputeProviderSettings, "partner").share_port = None
    db_session.flush()
    assert ask(db_session, 2) is None


def test_over_http(client, db_session, site, starts, monkeypatch) -> None:
    monkeypatch.setattr("krater.web.routers.partner_agent.current", lambda path: always_open())
    monkeypatch.setattr(agent, "AGENT_FRESH", timedelta(days=36500))
    monkeypatch.setattr(model_sharing, "AGENT_FRESH", timedelta(days=36500))
    site(1, files=[FILE], images=[IMAGE.sha256])
    starts(2)
    asked = {"image": IMAGE.sha256, "failed": []}
    assert client.post("/partner/v1/source", json=asked).status_code == 403
    signed = {"Authorization": f"Bearer {own_token('m-2')}"}
    answer = client.post("/partner/v1/source", json=asked, headers=signed)
    assert answer.json()["from"]["machine"].endswith("/m-1") and answer.headers["cache-control"] == "no-store"
    site(3)
    other = {"Authorization": f"Bearer {own_token('m-3')}"}
    assert client.post("/partner/v1/source", json=asked, headers=other).json() == {"from": None}
    assert db_session.scalar(sa.select(sa.func.count()).select_from(PartnerMachine)) == 3
