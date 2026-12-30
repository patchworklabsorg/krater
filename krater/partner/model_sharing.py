"""The machines of a partner's site pass public models and job images on to each other (docs/compute/models.md "Between
the machines of a site"), whatever job or project they are for, so that each leaves Krater's storage about once for each
site.

Each machine's agent says which kept files are on it, and how to reach it (`record`). A machine that needs a file asks
where to get it (`source`): from one that has it, else from one that asked before and is still getting it, else from
storage. Machines that get a file at once so stand in a line, and each passes on what it has. Nobody is sent to a
machine that began later, so no two wait for each other.

Of models, only files of public ones from Hugging Face have a ticket made for them, never a project's own inputs. The
asker checks each block against the sums that Krater made as it fetched the model, so it needn't trust the machine.

An image can be private to a project. So Krater makes a ticket for it only for a machine that it would send that image
from storage now (`krater.partner.agent.source` decides that). The asker checks the whole file before any use.

A model that no job uses stays on one machine of the site (`share_copies`), and the others are told to delete it
(`spare_files`).
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import clusters, model_layout
from krater.models import (
    ComputeInstance,
    ComputeJob,
    ComputeJobState,
    PartnerAssignment,
    PartnerFileFetch,
    PartnerMachine,
    StoredModel,
)
from krater.partner.client import AGENT_FRESH
from krater.services import provider_settings

_SHA256 = re.compile(r"[0-9a-f]{64}")
_MOST_FILES = 1000
_MOST_ADDRESSES = 8
#: A machine that asked so lately counts as getting the file, before its agent says that a part of it is there.
JUST_ASKED = timedelta(minutes=2)
#: One that asks again after this long, with nothing of the file there, goes to the end of the line.
FORGOTTEN = timedelta(minutes=10)
#: So long after a job ended its machines keep its model: a team often queues the next one then.
AFTER_A_JOB = timedelta(minutes=10)


def port(session: Session) -> int | None:
    """The port that agents listen on. `None`: an admin hasn't turned this on."""
    return provider_settings.get(session, "partner").share_port


def parse(value: object) -> dict[str, Any] | None:
    """What an agent says of itself (`shareReport` in runner/share.go). `None`: nothing usable."""
    if not isinstance(value, dict):
        return None
    port_, cert, key = value.get("port"), value.get("cert"), value.get("key")
    if not isinstance(port_, int) or isinstance(port_, bool) or not 1024 <= port_ < 65536:
        return None
    if not all(isinstance(each, str) and _SHA256.fullmatch(each) for each in (cert, key)):
        return None
    addresses = clusters.private_addresses(value.get("addresses"))[:_MOST_ADDRESSES]
    if not addresses:
        return None
    return {
        "port": port_,
        "cert": cert,
        "key": key,
        "addresses": addresses,
        "files": _ids(value.get("files")),
        "coming": _ids(value.get("coming")),
        "idle": _ids(value.get("idle")),
    }


def _ids(value: object) -> list[str]:
    found = value[:_MOST_FILES] if isinstance(value, list) else []
    return sorted({each for each in found if isinstance(each, str) and _SHA256.fullmatch(each)})


def record(session: Session, machine: PartnerMachine, share: dict[str, Any] | None) -> None:
    """Note what the machine's agent said in a poll."""
    if machine.share != share:
        machine.share = share
    if share is not None and share["files"]:
        done = sa.delete(PartnerFileFetch).where(
            PartnerFileFetch.machine_id == machine.id, PartnerFileFetch.file_id.in_(share["files"])
        )
        session.execute(done.execution_options(synchronize_session=False))


def shares(session: Session, machine: PartnerMachine | None, model: StoredModel) -> bool:
    """Whether `machine` gets the files of `model` from the others of its site."""
    return (
        machine is not None
        and machine.share is not None
        and model.repo is not None
        and (model.block_sums or model.in_parts)
        and port(session) is not None
    )


def machine_of(session: Session, instance: ComputeInstance) -> PartnerMachine | None:
    if instance.provider != "partner" or not instance.provider_machine_id:
        return None
    code, _, key = instance.provider_machine_id.partition("/")
    return session.scalar(
        sa.select(PartnerMachine).where(PartnerMachine.site_code == code, PartnerMachine.machine_key == key)
    )


def model_ahead(session: Session, machine: PartnerMachine, file_id: str) -> StoredModel | None:
    """The model with this file that Krater told the machine to get for a job that waits."""
    models = session.scalars(
        sa.select(StoredModel)
        .join(ComputeJob, ComputeJob.model_id == StoredModel.id)
        .where(ComputeJob.model_ahead_on == machine.name, ComputeJob.state == ComputeJobState.QUEUED)
        .distinct()
    )
    return next((model for model in models if file_id in file_ids(model)), None)


def file_ids(model: StoredModel, *, only: set[str] | None = None) -> set[str]:
    """What the machines call the model's files, for one from Hugging Face: a project's own files are never shared."""
    if model.repo is None:
        return set()
    return {model_layout.file_id(model.source, file) for file in model.files if only is None or file["name"] in only}


def image_id(sha256: str) -> str:
    """What the machines call an image among the files that they share. Never the id of a model's file, so a ticket for
    one is none for the other. The agent makes the same (`imageID` in runner/images.go)."""
    return hashlib.sha256(f"image/{sha256}".encode()).hexdigest()


def image_source(
    session: Session, machine: PartnerMachine, sha256: str, asked: dict[str, Any], *, now: datetime
) -> dict[str, Any]:
    """`source` for an image. The caller has checked that `machine` may have it."""
    if machine.share is None or port(session) is None:
        return {"from": None}
    return _from_site(session, machine, image_id(sha256), {**asked, "keeps": True}, now)


def source(
    session: Session, machine: PartnerMachine | None, model: StoredModel | None, asked: dict[str, Any], *, now: datetime
) -> dict[str, Any]:
    """Where `machine` gets the file `asked["file"]` of `model` from: `{"from": {...}}` for another machine, or
    `{"from": None}` for storage. `keeps`: it can pass the file on. `failed`: names of machines that it can't have it
    from. The caller commits."""
    file_id = asked.get("file")
    if machine is None or model is None or not shares(session, machine, model):
        return {"from": None}
    if not isinstance(file_id, str) or file_id not in file_ids(model):
        return {"from": None}
    return _from_site(session, machine, file_id, asked, now)


def _from_site(
    session: Session, machine: PartnerMachine, file_id: str, asked: dict[str, Any], now: datetime
) -> dict[str, Any]:
    failed = asked.get("failed") if isinstance(asked.get("failed"), list) else []
    # One at a time for each file: two that ask at once must not both be the first.
    session.execute(sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(f"{machine.site_code}/{file_id}"))))
    others = {each.id: each for each in _sharing(session, machine.site_code, now)}
    fetches = {
        row.machine_id: row
        for row in session.scalars(
            sa.select(PartnerFileFetch).where(
                PartnerFileFetch.file_id == file_id, PartnerFileFetch.machine_id.in_({*others, machine.id})
            )
        )
    }
    own = fetches.pop(machine.id, None)
    if own is not None and not _coming(own, machine, now, within=FORGOTTEN):
        session.delete(own)
        session.flush()
        own = None
    served: dict[Any, int] = {}
    for row in fetches.values():
        if row.source_id is not None and _coming(row, others[row.machine_id], now):
            served[row.source_id] = served.get(row.source_id, 0) + 1

    def fits(other: PartnerMachine) -> tuple[int, bool, int] | None:
        """How good a source it is, the least first: serves the fewest, then has it whole, then is last in line."""
        if other.name in failed:
            return None
        if other.id == machine.id and asked.get("keeps") is True:
            return None  # it looked here first: what it said in its last poll is gone, such as a damaged file
        load = served.get(other.id, 0)
        if file_id in other.share["files"]:
            return load, False, 0
        row = fetches.get(other.id)
        if row is None or not _coming(row, other, now) or (own is not None and row.number > own.number):
            return None
        if row.source_id == machine.id:
            return None  # it waits for this one, which had the file and lost it
        return load, True, -row.number

    found = [(rank, other.name, other) for other in others.values() if (rank := fits(other)) is not None]
    chosen, way = None, None
    for _, _, other in sorted(found, key=lambda each: each[:2]):
        way = _way(machine, other)
        if way is not None:
            chosen = other
            break
    if asked.get("keeps") is True:
        if own is None:
            own = PartnerFileFetch(machine_id=machine.id, file_id=file_id)
            session.add(own)
        own.source_id, own.asked_at = chosen.id if chosen is not None else None, now
        session.flush()
    if chosen is None:
        return {"from": None}
    return {
        "from": {
            "machine": chosen.name,
            "address": way,
            "port": chosen.share["port"],
            "cert": chosen.share["cert"],
            "ticket": hmac.new(chosen.share["key"].encode(), file_id.encode(), hashlib.sha256).hexdigest(),
        }
    }


def _sharing(session: Session, site_code: str, now: datetime) -> list[PartnerMachine]:
    """The site's machines that can pass files on now, as the database has them now: another machine's poll may have
    changed one that this session read earlier."""
    return list(
        session.scalars(
            sa.select(PartnerMachine)
            .where(
                PartnerMachine.site_code == site_code,
                PartnerMachine.available,
                PartnerMachine.trusted,
                PartnerMachine.last_seen_at >= now - AGENT_FRESH,
                PartnerMachine.share.is_not(None),
            )
            .execution_options(populate_existing=True)
        )
    )


def spare_files(session: Session, machine: PartnerMachine, *, now: datetime) -> list[str]:
    """The files that `machine` should delete: no job needs them there, and enough other machines have them. Call it
    last before the commit: it takes a lock of the site, so that two machines don't both rely on the other's copy."""
    if machine.share is None or not machine.share.get("idle") or port(session) is None:
        return []
    idle = set(machine.share["idle"]) - _wanted(session, machine, now)
    if not idle:
        return []
    session.flush()  # what this poll said, before the machines are read again
    locked = sa.func.pg_try_advisory_xact_lock(sa.func.hashtext(f"{machine.site_code}/copies"))
    if not session.scalar(sa.select(locked)):
        return []  # the next poll asks again
    others = {  # by certificate: a host can poll as two machines, and has one store
        other.share["cert"]: set(other.share["files"])
        for other in _sharing(session, machine.site_code, now)
        if other.share["cert"] != machine.share["cert"] and _way(machine, other) is not None
    }
    enough = provider_settings.get(session, "partner").share_copies or 1
    spare = sorted(each for each in idle if sum(each in files for files in others.values()) >= enough)
    if spare:  # from now on nobody counts on them
        gone = set(spare)
        left = {kind: [each for each in machine.share[kind] if each not in gone] for kind in ("files", "idle")}
        machine.share = {**machine.share, **left}
        session.flush()
    return spare


def _wanted(session: Session, machine: PartnerMachine, now: datetime) -> set[str]:
    """The files of models that jobs wait for, or had until just now, or have on `machine`."""
    here = (
        sa.select(ComputeInstance.job_id)
        .join(PartnerAssignment, PartnerAssignment.label == ComputeInstance.label)
        .where(PartnerAssignment.machine_id == machine.id, PartnerAssignment.released_at.is_(None))
    )
    waits = (ComputeJobState.QUEUED, ComputeJobState.STARTING, ComputeJobState.PAUSED)
    models = session.scalars(
        sa.select(StoredModel).where(
            StoredModel.repo.is_not(None),
            sa.exists().where(
                ComputeJob.model_id == StoredModel.id,
                ComputeJob.provider == "partner",
                sa.or_(ComputeJob.state.in_(waits), ComputeJob.ended_at >= now - AFTER_A_JOB, ComputeJob.id.in_(here)),
            ),
        )
    )
    ids: set[str] = set()
    for model in models:
        ids |= file_ids(model) | {piece["id"] for pieces in model.done.values() for piece in pieces}
    return ids


def files_of_job(session: Session, label: str) -> list[str]:
    """The large files of the public model of the job with this instance, which a machine may have. A machine of a split
    model gets pieces, and which isn't known before the cluster has its machines."""
    job = session.scalar(
        sa.select(ComputeJob)
        .join(ComputeInstance, ComputeInstance.job_id == ComputeJob.id)
        .where(ComputeInstance.label == label)
    )
    if job is None or job.model is None or job.model.repo is None or job.model_split:
        return []
    return sorted(file_ids(job.model, only=_large(job.model)))


def _large(model: StoredModel) -> set[str]:
    return {file["name"] for file in model.files if file["size"] >= model_layout.SUMS_FROM}


def machines_with(session: Session, model: StoredModel) -> tuple[set[str], set[str]]:
    """The names of the machines that say they have all large files of `model`, and of all that say what they have."""
    needed = file_ids(model, only=_large(model))
    have, say = set(), set()
    # Only the columns, not the machines: a machine already in the session keeps the `share` it was loaded with, which
    # can be None while the database's is not (another machine's poll committed it in between).
    rows = session.execute(
        sa.select(PartnerMachine.site_code, PartnerMachine.machine_key, PartnerMachine.share).where(
            PartnerMachine.share.is_not(None)
        )
    )
    for site_code, machine_key, share in rows:
        name = f"{site_code}/{machine_key}"  # as `PartnerMachine.name`
        say.add(name)
        if needed and needed <= set((share or {}).get("files", ())):
            have.add(name)
    return have, say


def _coming(row: PartnerFileFetch, machine: PartnerMachine, now: datetime, *, within: timedelta = JUST_ASKED) -> bool:
    return now - row.asked_at <= within or row.file_id in (machine.share or {}).get("coming", ())


def _way(machine: PartnerMachine, other: PartnerMachine) -> str | None:
    """The address of `other` for `machine`. Another project's folder on the same machine is reached the same way."""
    if other.id == machine.id:
        return other.share["addresses"][0]["address"]
    pair = clusters.pair(machine.share["addresses"], other.share["addresses"])
    return pair[1] if pair is not None else None


__all__ = [
    "file_ids",
    "files_of_job",
    "image_id",
    "image_source",
    "machine_of",
    "machines_with",
    "model_ahead",
    "parse",
    "port",
    "record",
    "shares",
    "source",
    "spare_files",
]
