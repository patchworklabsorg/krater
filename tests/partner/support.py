"""Test helpers for partner compute: a site, a client on the test's own session, an agent that polls, and prices."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import GpuPriceSample, PartnerMachine
from krater.partner import agent, machine_tokens
from krater.partner.client import PartnerClient
from krater.partner.sites import BusyTimes, Sites, parse
from krater.storage import FakeObjectStore

TOKEN = "partner-agent-token-for-tests"
CODE = "PTN-4821"
#: Where the SIFs are, for the links in a poll answer.
STORE = FakeObjectStore()
#: An RTX 3090's notional rate in the tests: the median of the price history's interruptible medians.
RATE = 150_000


def site_entry(**overrides) -> dict:
    entry = {
        "code": CODE,
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "timezone": "UTC",
        # Every day, 06:00 to 14:00 UTC.
        "windows": [{"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "start": "06:00", "end": "14:00"}],
    }
    entry.update(overrides)
    return entry


def make_sites(**overrides) -> Sites:
    return parse({"sites": [site_entry(**overrides)]})


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Lever:
    """What a test makes go wrong with the client's database."""

    def __init__(self) -> None:
        self.down = False
        self.lose_next = False


def sessions(db_session: Session, lever: Lever | None = None):
    """The client's sessions: the test's own (its writes roll back with the test)."""

    @contextmanager
    def scope() -> Iterator[Session]:
        if lever is not None and lever.down:
            raise sa.exc.OperationalError("SELECT 1", {}, Exception("the database timed out"))
        yield db_session
        db_session.commit()
        if lever is not None and lever.lose_next:
            lever.lose_next = False
            raise sa.exc.OperationalError("COMMIT", {}, Exception("the answer was lost"))

    return scope


def make_client(db_session: Session, sites: Sites, clock: Clock, lever: Lever | None = None, busy=None):
    return PartnerClient(sites, sessions=sessions(db_session, lever), busy=busy or BusyTimes(), clock=clock)


def price(db_session: Session, at: datetime, gpu_name: str = "RTX 3090", median: int = RATE) -> None:
    db_session.add(
        GpuPriceSample(
            sampled_at=at,
            provider="vast",
            gpu_name=gpu_name,
            rental_type="bid",
            num_gpus=1,
            disk_gb=32,
            offer_count=40,
            truncated=False,
            min_microusd=median - 50_000,
            p10_microusd=median - 20_000,
            median_microusd=median,
        )
    )
    db_session.flush()


def poll_body(machine: str = "m-1", *, gpus: int = 2, available: bool = True, jobs: list[dict] | None = None) -> dict:
    """A report on `machine`: two 24 GB RTX 3090s unless told otherwise."""
    return {
        "machine": machine,
        "gpus": [{"name": "NVIDIA GeForce RTX 3090", "memory_mb": 24_576}] * gpus,
        "cuda": "12.4",
        "disk_free_gb": 380,
        "available": available,
        "agent_version": "0.1.0",
        "jobs": jobs or [],
    }


def own_token(machine: str = "m-1", site_token: str = TOKEN) -> str:
    """The token that `machine`'s agent made for it."""
    return f"own-{machine}-{site_token}"


def give_token(db_session: Session, sites: Sites, body: dict, now: datetime, site_token: str = TOKEN) -> str:
    """The machine asks for its token, and is let in without an admin, whose part has its own tests."""
    token = own_token(body["machine"], site_token)
    sum_ = machine_tokens.digest(token)
    if agent.ask_for_token(db_session, sites, site_token, {**body, "token_sha256": sum_}, now=now) != {
        "state": machine_tokens.ASSIGNED
    }:
        machine = db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.asked_sha256 == sum_)).one()
        machine.token_sha256, machine.asked_sha256 = sum_, None
        db_session.flush()
    return token


def poll(
    db_session: Session,
    sites: Sites,
    now: datetime,
    *,
    machine: str = "m-1",
    gpus: int = 2,
    available: bool = True,
    jobs: list[dict] | None = None,
    token: str = TOKEN,
    runner_sha256: str | None = None,
) -> dict:
    """One poll from the agent on `machine` of the site with this `token`, signed in with the machine's own."""
    body = poll_body(machine, gpus=gpus, available=available, jobs=jobs)
    if sites.for_token(token) is not None:
        give_token(db_session, sites, body, now, token)
    return agent.poll(
        db_session, sites, own_token(machine, token), body, store=STORE, now=now, runner_sha256=runner_sha256
    )


def report(answer: dict, phase: str, detail: str | None = None) -> list[dict]:
    """The agent's report on every job of its last answer."""
    return [{"id": job["id"], "phase": phase, "detail": detail} for job in answer["jobs"]]


__all__ = [
    "CODE",
    "RATE",
    "STORE",
    "TOKEN",
    "Clock",
    "Lever",
    "make_client",
    "make_sites",
    "give_token",
    "own_token",
    "poll",
    "poll_body",
    "price",
    "report",
    "sessions",
    "site_entry",
    "timedelta",
]
