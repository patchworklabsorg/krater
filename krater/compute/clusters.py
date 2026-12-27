"""The machines of a cluster job: how they start together, what happens when one is lost, and how they end
(docs/compute/clusters.md).

Each machine is a `ComputeJob` row with a number, rented and watched by the scheduler like any other. What concerns
all of them is decided here, under the cluster's row lock, from two sides: the runners' calls (`join`, `beat`,
`command_ended`, `machine_exited`), so that a loss is seen in seconds, and the scheduler's passes (`settle`).

**Rounds.** The machines link up and start their commands together. That is a round. A runner restores its checkpoints,
makes a key, and joins; when all have joined, each gets the others' keys and addresses and starts its command. When a
machine is lost the next round begins: the others stop their commands, keep their machines and files, and join again
with new keys, and wait for the machine that takes the lost one's number.

**Lost.** A machine is lost when its runner has gone quiet and the other machines don't hear it either. Silence towards
Krater alone isn't enough: a deploy of the portal looks the same. While the others still hear it, it runs on.

**A crash** counts only once it is clear that no machine was lost, since the commands on the other machines crash then
too (`CRASH_HOLD`).

A machine's addresses go to the runners of its own cluster and to nothing else: no log, event or page has them.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import combinations
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import cluster_copies, interruptions, limits, metrics, spend
from krater.models import (
    ComputeCluster,
    ComputeClusterLink,
    ComputeClusterState,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
)
from krater.models.compute_job import ACTIVE_JOB_STATES, FINISHED_JOB_STATES
from krater.services import audit, saved_files, smoke
from krater.services.errors import InvalidState, ValidationFailed

#: How often the runner of a cluster's machine reports. Faster than a single job's: the other machines wait.
HEARTBEAT_SECONDS = 10
#: How often a runner asks again while it waits for the others.
WAIT_SECONDS = 3
#: A runner that hasn't reported for this long may be lost, and one that has this lately is there.
LOST_AFTER = timedelta(seconds=45)
FRESH = timedelta(seconds=25)
#: While the machines wait for each other, one that is still silent this long after that was first seen is lost.
GONE_AFTER = timedelta(seconds=45)
#: How long a crash waits for the news that a machine was lost.
CRASH_HOLD = timedelta(seconds=90)
#: Machines that report but don't hear each other for this long start again together; the second time within
#: `FAULT_WINDOW`, the one that most of them don't hear is replaced.
FAULT_AFTER = timedelta(seconds=60)
FAULT_WINDOW = timedelta(hours=1)
#: Once machine 1's command has ended well, the others have this long to end too.
OTHERS_END = timedelta(minutes=5)
#: How long a machine may take to save its results after the cluster ended.
SAVE_LIMIT = timedelta(minutes=15)
#: A cluster that is short of a machine keeps the others this long, then gives them back and goes first in the queue.
REPLACE_LIMIT = timedelta(hours=1)
#: This many losses within the window end the cluster: something else is wrong.
MAX_LOSSES, LOSS_WINDOW = 5, timedelta(hours=1)
#: Machines that are lost this soon after another one count as one loss with it: a power cut, or a switch.
AT_ONCE = timedelta(minutes=3)
#: A machine that clusters lost this often within the window gets no more of their work until an admin looks at it.
BENCH_LOSSES, BENCH_WINDOW = 2, timedelta(hours=6)

#: `destroy_reason` of a machine that a cluster lost. Its place goes back in the queue.
MACHINE_LOST = "lost by its cluster"
#: The same, when most of the cluster's machines went quiet with it: Krater or the site's network was away. It counts
#: against neither the machine nor the cluster.
SITE_QUIET = "its site went quiet"
LOST_EVENT = "cluster_machine_lost"
#: Its machine is gone, and that doesn't count as a loss (`MAX_LOSSES`).
GONE_EVENT = "cluster_machine_gone"
#: How long after a machine was given up it still says something about the others: a pass or two.
JUST_GONE = timedelta(minutes=2)
FAULT_EVENT = "cluster_links_down"

#: `actor=None` audit events for the project's channel (`krater.services.slack_notify`).
AUDIT_LOST = "compute_cluster_machine_lost"
AUDIT_BACK = "compute_cluster_running_again"

#: How long the machines try to copy one step before they turn to a newer one.
COPY_LIMIT = timedelta(hours=3)

MAX_ADDRESSES = 8
MAX_STEPS = 1000
MAX_STEP = 2**62
#: Private addresses. Two machines link up over these if they can, else over public ones of one network (`pair`).
_LOCAL = [ipaddress.ip_network(text) for text in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


def lock(session: Session, cluster_id: uuid.UUID) -> ComputeCluster:
    """The cluster's row as it is now, held until this transaction ends."""
    session.flush()  # Krater's sessions don't autoflush, and the read would drop what isn't written yet
    return session.scalar(
        sa.select(ComputeCluster)
        .where(ComputeCluster.id == cluster_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def lock_if_free(session: Session, cluster_id: uuid.UUID) -> ComputeCluster | None:
    """`lock`, or None when another transaction holds the row. For a heartbeat that has written its machine's own row:
    who holds the cluster's may want that one next, and each would wait for the other."""
    session.flush()
    return session.scalar(
        sa.select(ComputeCluster)
        .where(ComputeCluster.id == cluster_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )


def members_of(session: Session, cluster: ComputeCluster) -> list[ComputeJob]:
    """The rows of its machines as they are now, by number."""
    session.flush()  # before a read that replaces what this session holds
    return list(
        session.scalars(
            sa.select(ComputeJob)
            .where(ComputeJob.cluster_id == cluster.id)
            .order_by(ComputeJob.cluster_number)
            .execution_options(populate_existing=True)
        )
    )


def current(job: ComputeJob) -> ComputeInstance | None:
    """The machine that has this place of the cluster now: none once Krater decided to give it up."""
    live = [row for row in job.instances if row.is_live]
    return live[-1] if live and live[-1].destroy_requested_at is None else None


def event(
    session: Session, job: ComputeJob, kind: str, message: str, *, now: datetime, instance=None, **payload
) -> None:
    session.add(
        ComputeEvent(
            job_id=job.id,
            instance_id=instance.id if instance is not None else None,
            kind=kind,
            message=message,
            payload=payload,
            at=now,
        )
    )


def _links(session: Session, cluster: ComputeCluster) -> dict[int, ComputeClusterLink]:
    """The machines that joined this round and still belong to the cluster, by number."""
    rows = session.execute(
        sa.select(ComputeJob.cluster_number, ComputeClusterLink)
        .join(ComputeInstance, ComputeInstance.id == ComputeClusterLink.instance_id)
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(
            ComputeClusterLink.cluster_id == cluster.id,
            ComputeClusterLink.round == cluster.round,
            ComputeInstance.destroy_requested_at.is_(None),
            ComputeInstance.destroyed_at.is_(None),
        )
    )
    return dict(sorted((number, link) for number, link in rows))


def ready(session: Session, cluster: ComputeCluster) -> set[int]:
    """The numbers of the machines that are ready for the round that begins next, or runs."""
    return set(_links(session, cluster))


def _events_since(session: Session, cluster: ComputeCluster, kind: str, since: datetime) -> int:
    session.flush()
    return session.scalar(
        sa.select(sa.func.count())
        .select_from(ComputeEvent)
        .join(ComputeJob, ComputeJob.id == ComputeEvent.job_id)
        .where(ComputeJob.cluster_id == cluster.id, ComputeEvent.kind == kind, ComputeEvent.at >= since)
    )


# -- What runners send -------------------------------------------------------------------------------------------


def _key(value: Any) -> str:
    try:
        if isinstance(value, str) and len(value) == 44 and len(base64.b64decode(value, validate=True)) == 32:
            return value
    except (binascii.Error, ValueError):
        pass
    raise ValidationFailed({"public_key": "Send a WireGuard public key."})


def _private(address: str | ipaddress.IPv4Address) -> bool:
    return any(ipaddress.IPv4Address(address) in net for net in _LOCAL)


def _addresses(value: Any) -> list[dict[str, Any]]:
    wrong = ValidationFailed(
        {"addresses": f"Send 1 to {MAX_ADDRESSES} IPv4 addresses of its networks with prefix and mbps."}
    )
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ADDRESSES:
        raise wrong
    found = []
    for item in value:
        try:
            address = ipaddress.IPv4Address(item["address"])
            prefix, mbps = int(item["prefix"]), int(item.get("mbps") or 0)
        except (TypeError, KeyError, ValueError, AttributeError):
            raise wrong from None
        if not 1 <= prefix <= 32 or not 0 <= mbps <= 10_000_000:
            raise wrong
        if _private(address) or address.is_global:  # not a link's own, a carrier's or an example
            found.append({"address": str(address), "prefix": prefix, "mbps": mbps})
    if not found:
        raise wrong
    return found


def private_addresses(value: Any) -> list[dict[str, Any]]:
    """Those of a machine that said which addresses it has, without the public ones. None that makes sense: none."""
    try:
        return [each for each in _addresses(value) if _private(each["address"])]
    except ValidationFailed:
        return []


def _copies(value: Any, machines: int) -> dict[str, dict[str, int]]:
    """The copies on a machine: number -> step -> round. What isn't that is left out."""
    if not isinstance(value, dict):
        return {}
    found: dict[str, dict[str, int]] = {}
    for number, steps in list(value.items())[:machines]:
        if not (number.isascii() and number.isdigit() and 1 <= int(number[:9]) <= machines and isinstance(steps, dict)):
            continue
        kept = {
            step: round_
            for step, round_ in list(steps.items())[:MAX_STEPS]
            if step.isascii() and step.isdigit() and len(step) < 20 and int(step) <= MAX_STEP
            if isinstance(round_, int) and not isinstance(round_, bool) and 0 < round_ < 2**31
        }
        if kept:
            found[number] = kept
    return found


def _have(link: ComputeClusterLink, payload: dict[str, Any], cluster: ComputeCluster) -> None:
    """Note what a runner says it has. One from before copies says only its steps, when it joins."""
    link.steps = _numbers(payload.get("steps"), MAX_STEP, MAX_STEPS)
    link.stored = _numbers(payload.get("stored"), MAX_STEP, MAX_STEPS)
    link.copies = _copies(payload.get("copies"), cluster.machines)
    link.fetches, link.keeps = payload.get("fetches") is True, payload.get("keeps") is True


def _losses_since(session: Session, cluster: ComputeCluster, since: datetime) -> int:
    """How often it lost machines: those within `AT_ONCE` of the first of them are one loss."""
    session.flush()
    times = session.scalars(
        sa.select(ComputeEvent.at)
        .join(ComputeJob, ComputeJob.id == ComputeEvent.job_id)
        .where(ComputeJob.cluster_id == cluster.id, ComputeEvent.kind == LOST_EVENT, ComputeEvent.at >= since)
        .order_by(ComputeEvent.at)
    )
    count, first = 0, None
    for at in times:
        if first is None or at - first > AT_ONCE:
            count, first = count + 1, at
    return count


def _speeds(value: Any, machines: int, own: int) -> list[dict[str, Any]] | None:
    """The speeds of a machine's links: one for each other machine of the cluster, and nothing else that it sent."""
    found: dict[int, dict[str, Any]] = {}
    for item in value[:machines] if isinstance(value, list) else []:
        peer = item.get("machine") if isinstance(item, dict) else None
        if not isinstance(peer, int) or isinstance(peer, bool) or not 1 <= peer <= machines or peer == own:
            continue
        figures = {key: metrics.number(item.get(key), 0, metrics.MAX_BPS) for key in ("in_bps", "out_bps")}
        kept = {key: each for key, each in figures.items() if each is not None}
        if kept:
            found[peer] = {"machine": peer, **kept}
    return [found[peer] for peer in sorted(found)] or None


def _held(links: dict[int, ComputeClusterLink]) -> dict[int, cluster_copies.Held]:
    return {
        number: cluster_copies.Held(
            steps=frozenset(link.steps),
            stored=frozenset(link.stored),
            copies={int(n): {int(step): r for step, r in steps.items()} for n, steps in link.copies.items()},
            keeps=link.keeps,
        )
        for number, link in links.items()
    }


def _numbers(value: Any, highest: int, limit: int) -> list[int]:
    if not isinstance(value, list) or len(value) > limit:
        return []
    return sorted({n for n in value if isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= highest})


def pair(ours: list[dict[str, Any]], theirs: list[dict[str, Any]]) -> tuple[str, str] | None:
    """The addresses that two machines use for each other, ours first: the fastest private network that both are on, or
    else the fastest public one, or else the first private address of each. Both sides get the same pair whichever is
    asked for first. `None` when only public addresses of different networks are left: the way between those may be the
    internet, which the machines never use for this."""
    best: tuple[bool, int, str, str] | None = None
    for a in ours:
        network = ipaddress.ip_network(f"{a['address']}/{a['prefix']}", strict=False)
        for b in theirs:
            if a["address"] == b["address"] or a["prefix"] != b["prefix"]:
                continue  # the same address on two machines is one of the machine's own networks, not a shared one
            if ipaddress.IPv4Address(b["address"]) not in network:
                continue
            found = (_private(a["address"]), min(a["mbps"], b["mbps"]), a["address"], b["address"])
            # By speed; then by the two addresses in one order, which is the same from both sides.
            if best is None or (found[:2], sorted(found[2:])) > (best[:2], sorted(best[2:])):
                best = found
    if best is not None:
        return best[2], best[3]
    first = next((a["address"] for a in ours if _private(a["address"])), None)
    other = next((b["address"] for b in theirs if _private(b["address"])), None)
    return (first, other) if first is not None and other is not None and first != other else None


def _apart(links: dict[int, ComputeClusterLink]) -> list[tuple[int, int]]:
    """The machines that have no way to each other, two by two."""
    return [(a, b) for a, b in combinations(links, 2) if pair(links[a].addresses, links[b].addresses) is None]


def _part(
    session: Session,
    cluster: ComputeCluster,
    links: dict[int, ComputeClusterLink],
    apart: list[tuple[int, int]],
    *,
    now: datetime,
) -> None:
    """Machines that can't reach each other don't start. A cluster that ran before gets another machine instead of the
    one that came last."""
    one, other = apart[0]
    if cluster.started_at is None:
        words = f"Machines {one} and {other} have no network in common, so they can't work together."
        end(session, cluster, ComputeClusterState.FAILED, words, now=now)
        return
    numbers = {number for two in apart for number in two}
    came = {number: session.get_one(ComputeInstance, links[number].instance_id) for number in numbers}
    number = max(came, key=lambda n: (sum(n in two for two in apart), came[n].created_at, n))
    lose(session, cluster, came[number], "it has no network in common with the others", now=now)


def resume_step(steps: Iterable[list[int]]) -> int | None:
    """The newest step that every machine has a finished checkpoint of. After a loss the machines that stayed have newer
    ones than the machine that comes in, which has only what was stored."""
    common: set[int] | None = None
    for each in steps:
        common = set(each) if common is None else common & set(each)
    return max(common) if common else None


# -- Runners' calls ------------------------------------------------------------------------------------------------


def _over(cluster: ComputeCluster) -> dict[str, Any]:
    return {"state": "over", "round": cluster.round}


def join(session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    """This machine is ready for the round. Answers `wait` until all are, then `ready` with the others' keys and
    addresses. The runner repeats the call, with the same key, until then."""
    job = instance.job
    if job.cluster_id is None:
        raise InvalidState("This job runs on one machine.")
    key, addresses = _key(payload.get("public_key")), _addresses(payload.get("addresses"))
    cluster = lock(session, job.cluster_id)
    if cluster.is_final:
        return _over(cluster)
    if payload.get("fetches") is True and _old_runners(session, cluster, instance):
        return {"state": "restore", "round": cluster.round}
    link = session.get(ComputeClusterLink, instance.id)
    if link is not None and link.round == cluster.round and link.public_key != key and _running(cluster):
        # Its command can't still run with the key that the others know: they all start again.
        _next_round(session, cluster, "A machine started again, so all of them do.", now=now)
    if link is None:
        link = ComputeClusterLink(instance_id=instance.id, cluster_id=cluster.id, joined_at=now)
        session.add(link)
    if link.round != cluster.round or link.public_key != key:
        link.joined_at = now
        link.silent, link.silent_since, link.reported_at = [], None, None
        link.exit_code = link.exited_at = link.speeds = None
    if not _running(cluster):
        link.silent_since = None  # it answers (`_judge_waiting`)
    link.round, link.public_key, link.addresses = cluster.round, key, addresses
    _have(link, payload, cluster)
    instance.last_heartbeat_at = now
    session.flush()
    links = _links(session, cluster)
    # One that joined before an older runner still has its steps in storage alone. It gets them all when it asks again
    # (`_old_runners`). Without that the machines would have no step in common, and begin from nothing.
    mixed = not _running(cluster) and len({other.fetches for other in links.values()}) > 1
    if len(links) < cluster.machines or mixed:
        return {"state": "wait", "round": cluster.round, "ready": len(links), "again_seconds": WAIT_SECONDS}
    if not _running(cluster) and (apart := _apart(links)):
        _part(session, cluster, links, apart, now=now)
        return _over(cluster) if cluster.is_final else {"state": "wait", "round": cluster.round, "ready": 0}
    if not _running(cluster):
        _start_round(session, cluster, links, now=now)
        if cluster.is_final:
            return _over(cluster)
    peers = []
    for number, other in links.items():
        if other is not link:
            # One whose network went away since the round began still gets an answer: its link then stays silent.
            local, remote = pair(link.addresses, other.addresses) or (
                link.addresses[0]["address"],
                other.addresses[0]["address"],
            )
            peers.append({"number": number, "public_key": other.public_key, "local": local, "remote": remote})
    return {
        "state": "ready",
        "round": cluster.round,
        "peers": peers,
        "resume_step": cluster.resume_step,
        "restarts": cluster.restarts,
        "fetch": cluster.fetch,
    }


def _old_runners(session: Session, cluster: ComputeCluster, instance: ComputeInstance) -> bool:
    """Whether another machine that joined this round has a runner from before copies, which neither sends nor gets any.
    What a machine said in an earlier round doesn't count: it may have got all from storage then, and fetch now."""
    return (
        session.scalar(
            sa.select(ComputeClusterLink.instance_id)
            .join(ComputeInstance, ComputeInstance.id == ComputeClusterLink.instance_id)
            .where(
                ComputeClusterLink.cluster_id == cluster.id,
                ComputeClusterLink.instance_id != instance.id,
                ComputeClusterLink.round == cluster.round,
                ComputeClusterLink.fetches.is_(False),
                ComputeInstance.destroy_requested_at.is_(None),
                ComputeInstance.destroyed_at.is_(None),
            )
            .limit(1)
        )
        is not None
    )


def gets_checkpoint(session: Session, instance: ComputeInstance) -> bool:
    """Whether this machine still gets the step that its round goes on from. The commands of all wait for it."""
    cluster = instance.job.cluster
    steps = [each["step"] for each in cluster.fetch if each["machine"] == instance.job.cluster_number]
    if not steps or not _running(cluster):
        return False
    link = session.get(ComputeClusterLink, instance.id)
    # Or a later one: jobs delete their old steps.
    return link is not None and link.round == cluster.round and max(link.steps, default=-1) < max(steps)


def fetch_failed(
    session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime
) -> dict[str, Any]:
    """The machine couldn't get the round's step from the one that has the copy. All of them start again, after a few
    times without that copy. When its own disk has no room for it (`full`), another machine takes its place instead: the
    copy is good, and without it all would go on from an older step."""
    job = instance.job
    if job.cluster_id is None:
        raise InvalidState("This job runs on one machine.")
    cluster = lock(session, job.cluster_id)
    instance.last_heartbeat_at = now
    if cluster.is_final:
        return _over(cluster)
    number = job.cluster_number
    said = {"machine": number, "step": payload.get("step"), "from": payload.get("from")}
    if payload.get("round") == cluster.round and said in cluster.fetch and payload.get("full") is True:
        lose(session, cluster, instance, "its disk can't take its checkpoint", now=now)
    elif payload.get("round") == cluster.round and said in cluster.fetch:
        cluster.failed_copies = [*cluster.failed_copies, [number, said["from"]]][-200:]
        words = f"Machine {number} couldn't get its checkpoint of step {said['step']} from machine {said['from']}."
        event(session, job, "cluster_copy_failed", words, now=now, instance=instance)
        _next_round(session, cluster, f"{words} All of them start again.", now=now)
    return {"state": "again", "round": cluster.round}


def _running(cluster: ComputeCluster) -> bool:
    return cluster.state is ComputeClusterState.RUNNING


def _start_round(
    session: Session, cluster: ComputeCluster, links: dict[int, ComputeClusterLink], *, now: datetime
) -> None:
    held = _held(links)
    if all(link.fetches for link in links.values()):
        found = cluster_copies.plan(held, cluster.resumes, cluster.failed_copies)
        if found.step is None and cluster.failed_copies:
            lost = cluster_copies.plan(held, cluster.resumes)
            if lost.step is not None:  # to begin again from nothing would throw the work away
                words = (
                    f"A machine couldn't get its checkpoint of step {lost.step} from the machine that has it. "
                    "What is in Krater's storage is kept."
                )
                end(session, cluster, ComputeClusterState.FAILED, words, now=now)
                return
        cluster.resume_step, cluster.fetch = found.step, found.fetch
    else:
        cluster.resume_step, cluster.fetch = resume_step(link.steps for link in links.values()), []
    cluster.resumes = cluster_copies.note_resume(cluster.resumes, cluster.round, cluster.resume_step)
    cluster.copy_step = cluster.copy_since = None
    again = cluster.started_at is not None
    cluster.state, cluster.state_reason = ComputeClusterState.RUNNING, None
    cluster.round_started_at = now
    cluster.started_at = cluster.started_at or now
    first = members_of(session, cluster)[0]
    if not again:
        event(session, first, "cluster_running", f"All {cluster.machines} machines are ready. They start.", now=now)
    else:
        cluster.restarts += 1
        at = f" from step {cluster.resume_step}" if cluster.resume_step is not None else ""
        event(session, first, "cluster_running", f"All {cluster.machines} machines run again{at}.", now=now)
        if cluster.degraded_at is not None:
            _notice(session, cluster, AUDIT_BACK, minutes=int((now - cluster.degraded_at).total_seconds() // 60))
    cluster.degraded_at = None
    session.flush()


def _notice(session: Session, cluster: ComputeCluster, action: str, **details: Any) -> None:
    first = members_of(session, cluster)[0]
    audit.record(
        session,
        None,
        action,
        project=cluster.project,
        payload={
            "job_id": str(first.id),
            "job_name": cluster.name,
            "owner_id": str(cluster.submitter_id),
            "machines": cluster.machines,
            **details,
        },
    )


def _next_round(session: Session, cluster: ComputeCluster, reason: str, *, now: datetime) -> None:
    """Every machine stops its command and joins again (`beat` tells them)."""
    cluster.round += 1
    cluster.round_started_at = None
    if cluster.state is ComputeClusterState.RUNNING:
        cluster.state = ComputeClusterState.STARTING
    cluster.state_reason = reason
    session.flush()


def lock_to_judge(session: Session, instance: ComputeInstance, payload: Any) -> None:
    """Lock the cluster before a heartbeat writes the machine's own row, when `beat` may give another machine up. In the
    other order, two machines that blame each other in one moment would each wait for the other's row."""
    cluster = instance.job.cluster
    said = payload if isinstance(payload, dict) else {}
    crashed = sa.select(ComputeClusterLink.instance_id).where(
        ComputeClusterLink.cluster_id == cluster.id, ComputeClusterLink.exit_code != 0
    )
    if _numbers(said.get("silent"), cluster.machines, cluster.machines) or session.scalar(crashed.limit(1)):
        lock(session, cluster.id)


def beat(session: Session, instance: ComputeInstance, payload: Any, *, now: datetime) -> dict[str, Any]:
    """What the runner says about the links in its heartbeat, `{"round", "silent": [numbers], "links": [speeds]}`, and
    what it gets back: the round it should be in, and whether the cluster is over."""
    cluster = instance.job.cluster
    session.refresh(cluster)
    said = payload if isinstance(payload, dict) else {}
    copying: dict[str, Any] = {}
    link = session.get(ComputeClusterLink, instance.id)
    if link is not None and said.get("round") == cluster.round == link.round and not cluster.is_final:
        silent = _numbers(said.get("silent"), cluster.machines, cluster.machines)
        link.silent, link.reported_at = silent, now
        link.silent_since = (link.silent_since or now) if silent else None
        link.speeds = _speeds(said.get("links"), cluster.machines, instance.job.cluster_number)
        if link.fetches and "steps" in said:
            _have(link, said, cluster)
            copying = _copying(session, cluster, instance.job.cluster_number, now=now)
        session.flush()
        # `lock_to_judge` has the cluster already, unless a command crashed since: then the next heartbeat judges.
        judge = silent or _crashed(_links(session, cluster))
        if judge and lock_if_free(session, cluster.id) is not None:
            _judge(session, cluster, now=now)
    elif link is not None and link.speeds is not None:
        # Its round is over. Only its own row: the others' heartbeats lock theirs before the cluster's.
        link.speeds = None
        session.flush()
    return {"round": cluster.round, "state": "over" if cluster.is_final else "going", **copying}


def _copying(session: Session, cluster: ComputeCluster, number: int, *, now: datetime) -> dict[str, Any]:
    """What the machine copies now and to which one, the steps that must stay on all of them, and the newest step that
    all have in storage and that is safe: which stored ones a machine may delete follows from these."""
    session.flush()
    links = _links(session, cluster)
    if not _running(cluster) or len(links) < cluster.machines or not all(link.fetches for link in links.values()):
        return {}
    held = _held(links)
    if cluster.failed_copies and all(cluster.resume_step in has.steps for has in held.values()):
        cluster.failed_copies = []  # all of them got what they needed: the next time is another matter

    def choose() -> int | None:
        late = cluster.copy_since is not None and now - cluster.copy_since >= COPY_LIMIT
        return cluster_copies.next_copy(held, cluster.resumes, cluster.copy_step, give_up=late)

    if choose() != cluster.copy_step:
        round_ = cluster.round
        locked = lock_if_free(session, cluster.id) is not None  # else the next heartbeat chooses
        if cluster.round != round_:
            return {}
        if locked and (step := choose()) != cluster.copy_step:
            cluster.copy_step, cluster.copy_since = step, now if step is not None else None
    step = cluster.copy_step
    order = {"step": step, "to": cluster_copies.holder_for(held, number)} if step is not None else None
    return {
        "copy": order,
        "keep": cluster_copies.keep(held, cluster.resumes),
        "stored": cluster_copies.stored_everywhere(held),
        "safe": next(iter(cluster_copies.safe_steps(held, cluster.resumes)), None),
    }


def protection(session: Session, cluster: ComputeCluster) -> dict[str, Any] | None:
    """What the loss of one machine would cost a running cluster: `step` is the one that it would go on from, `None` for
    the beginning, and `newest` the last one that every machine finished. `None`: nobody knows."""
    if not _running(cluster):
        return None
    links = _links(session, cluster)
    if len(links) < cluster.machines or not all(link.fetches for link in links.values()):
        return None
    held = _held(links)
    newest = max(frozenset.intersection(*(has.steps for has in held.values())), default=None)
    return {"step": next(iter(cluster_copies.safe_steps(held, cluster.resumes)), None), "newest": newest}


def public_links(session: Session, cluster: ComputeCluster) -> tuple[int, int] | None:
    """How many of a running cluster's links use public addresses, and how many links it has. For admins."""
    if not _running(cluster):
        return None
    links = _links(session, cluster)
    pairs = [pair(a.addresses, b.addresses) for a, b in combinations(links.values(), 2)]
    known = [found for found in pairs if found is not None]
    return (sum(not _private(found[0]) for found in known), len(known)) if known else None


@dataclass(frozen=True)
class LinkSpeeds:
    """What goes over a running cluster's links, in bytes per second since the heartbeat before. For admins."""

    #: By machine number: (in, out), each summed over its links; None without a figure.
    machines: dict[int, tuple[float | None, float | None]]
    #: The two machines whose link moves the least, in and out together as one of them says, and how much that is.
    slowest: tuple[int, int, float]


def link_speeds(session: Session, cluster: ComputeCluster, *, now: datetime) -> LinkSpeeds | None:
    """What the machines said lately of their links. None when nobody did, or the cluster doesn't run."""
    if not _running(cluster):
        return None
    machines: dict[int, tuple[float | None, float | None]] = {}
    links_seen: list[tuple[float, int, int]] = []
    for own, link in _links(session, cluster).items():
        if not link.speeds or link.exited_at is not None or link.reported_at is None:
            continue
        if now - link.reported_at >= LOST_AFTER:
            continue
        sums: list[float | None] = []
        for key in ("in_bps", "out_bps"):
            known = [each[key] for each in link.speeds if key in each]
            sums.append(sum(known) if known else None)
        machines[own] = (sums[0], sums[1])
        for each in link.speeds:
            peer = each["machine"]
            total = each.get("in_bps", 0) + each.get("out_bps", 0)
            links_seen.append((total, min(own, peer), max(own, peer)))
    if not links_seen:
        return None
    total, first, second = min(links_seen)
    return LinkSpeeds(machines=machines, slowest=(first, second, total))


def over_ones(session: Session, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """Of these, the clusters that nobody goes on with: over and saved, or unknown."""
    wanted = set(ids)
    if not wanted:
        return set()
    unfinished = sa.exists().where(
        ComputeJob.cluster_id == ComputeCluster.id, ComputeJob.state.not_in(FINISHED_JOB_STATES)
    )
    alive = sa.select(ComputeCluster.id).where(
        ComputeCluster.id.in_(wanted), sa.or_(ComputeCluster.ended_at.is_(None), unfinished)
    )
    return wanted - set(session.scalars(alive))


def last_machines(session: Session, cluster: ComputeCluster) -> dict[int, str]:
    """The machine that had each number last, by its provider's id."""
    rows = session.execute(
        sa.select(ComputeJob.cluster_number, ComputeInstance.provider_machine_id)
        .join(ComputeInstance, ComputeInstance.job_id == ComputeJob.id)
        .where(ComputeJob.cluster_id == cluster.id, ComputeInstance.provider_machine_id.is_not(None))
        .order_by(ComputeInstance.created_at)
    )
    return {number: machine for number, machine in rows}


def command_ended(
    session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime
) -> dict[str, Any]:
    """The machine's command ended in this round. Answers `wait` while that isn't decided for the whole cluster, `again`
    when a new round began, or `over`: save the results and report the exit."""
    job = instance.job
    if job.cluster_id is None:
        raise InvalidState("This job runs on one machine.")
    code = payload.get("exit_code")
    if not isinstance(code, int) or isinstance(code, bool):
        raise ValidationFailed({"exit_code": "Send the command's exit code."})
    cluster = lock(session, job.cluster_id)
    instance.last_heartbeat_at = now
    if cluster.is_final:
        return _over(cluster)
    link = session.get(ComputeClusterLink, instance.id)
    if link is None or payload.get("round") != cluster.round or link.round != cluster.round:
        return {"state": "again", "round": cluster.round}
    if link.exited_at is None:
        link.exit_code, link.exited_at = code, now
        event(
            session,
            job,
            "cluster_command_ended",
            f"The command on machine {job.cluster_number} ended with code {code}.",
            now=now,
            instance=instance,
            exit_code=code,
        )
        session.flush()
    before = cluster.round
    _judge(session, cluster, now=now)
    if cluster.is_final:
        return _over(cluster)
    return {"state": "again" if cluster.round != before else "wait", "round": cluster.round, "again_seconds": 5}


def _crashed(links: dict[int, ComputeClusterLink]) -> tuple[int, ComputeClusterLink] | None:
    """The machine whose command failed first in this round."""
    failed = [(link.exited_at, number) for number, link in links.items() if link.exit_code]
    return (min(failed)[1], links[min(failed)[1]]) if failed else None


def _judge(session: Session, cluster: ComputeCluster, *, now: datetime) -> None:
    """Decide, from what all the machines said, if one is lost or the job is done. The cluster is locked."""
    if not _running(cluster):
        _judge_waiting(session, cluster, now=now)
        return
    links = _links(session, cluster)
    crash = _crashed(links)

    def quiet_for(link: ComputeClusterLink) -> timedelta:
        return now - (link.instance.last_heartbeat_at or link.joined_at)

    def reports(link: ComputeClusterLink) -> bool:
        """Its links are up and it said lately what it hears. They go down when its command ends."""
        return link.exited_at is None and link.reported_at is not None and now - link.reported_at < FRESH

    going = {number: link for number, link in links.items() if link.exited_at is None}
    lost = []
    for number, link in going.items():
        if quiet_for(link) < LOST_AFTER:
            continue
        others = [other for other in links.values() if other is not link]
        there = [other for other in others if quiet_for(other) < FRESH]
        if 2 * len(there) < len(others):
            continue  # most of them are quiet: that is Krater or the network, not one machine
        miss = sum(number in other.silent for other in there if reports(other))
        hear = sum(number not in other.silent for other in there if reports(other))
        # With a crash there may be nobody left who listens: then its own silence has to do.
        if miss > hear or (miss == hear and (miss or crash is not None)):
            lost.append(link.instance)
    for instance in lost:  # all of them now: once the next round begins, nobody says any more whom it hears
        if not cluster.is_final:
            lose(session, cluster, instance, "it stopped answering", now=now)
    if lost:
        return

    blamed: Counter[int] = Counter()
    for link in going.values():
        if reports(link) and link.silent_since is not None and now - link.silent_since >= FAULT_AFTER:
            blamed.update(n for n in link.silent if n in going and quiet_for(going[n]) < FRESH)
    if blamed:
        most = max(blamed, key=lambda n: (blamed[n], n))
        if _events_since(session, cluster, FAULT_EVENT, now - FAULT_WINDOW):
            lose(session, cluster, going[most].instance, "the others couldn't reach it", now=now)
            return
        words = "Machines of the cluster couldn't reach each other, so all of them start again."
        event(session, links[most].instance.job, FAULT_EVENT, words, now=now, instance=links[most].instance)
        _next_round(session, cluster, words, now=now)
        return

    if crash is not None:
        number, link = crash
        if now - link.exited_at >= CRASH_HOLD:
            end(
                session,
                cluster,
                ComputeClusterState.FAILED,
                f"The command on machine {number} ended with code {link.exit_code}.",
                now=now,
            )
        return
    main = links.get(1)
    if len(links) == cluster.machines and (
        not going or (main is not None and main.exited_at is not None and now - main.exited_at >= OTHERS_END)
    ):
        tested = links[1].instance.job.smoke_minutes
        reason = smoke.passed_reason(tested, stopped=True) if tested else "Finished."
        end(session, cluster, ComputeClusterState.SUCCEEDED, reason, now=now)


def _judge_waiting(session: Session, cluster: ComputeCluster, *, now: datetime) -> None:
    """Give up a machine that stops answering while the machines wait for each other. Their links are down then, so
    none of them can say that it still hears it, and Krater may only just be back itself: it must stay silent, with
    most of the others there, from one look to a later one. (`silent_since` of its own link holds the first.)"""
    joined = []
    for job in members_of(session, cluster):
        row = current(job)
        link = session.get(ComputeClusterLink, row.id) if row is not None else None
        if link is not None:
            heard_at = [link.joined_at, row.last_heartbeat_at, row.watch_resumed_at]
            joined.append((row, link, now - max(at for at in heard_at if at is not None)))
    for row, link, quiet in joined:
        others = [other for each, _, other in joined if each is not row]
        there = sum(other < FRESH for other in others)
        if quiet < LOST_AFTER or not there or 2 * there < len(others):
            link.silent_since = None
        elif link.silent_since is None:
            link.silent_since = now
        elif now - link.silent_since >= GONE_AFTER and not cluster.is_final:
            lose(session, cluster, row, "it stopped answering", now=now)


def heard(session: Session, instance: ComputeInstance, *, now: datetime) -> bool:
    """Whether another machine of its cluster still hears this one, though Krater doesn't. Then it runs on."""
    cluster = instance.job.cluster
    if cluster is None or not _running(cluster):
        return False
    number = instance.job.cluster_number
    links = _links(session, cluster)
    return number in links and any(
        other != number
        and link.exited_at is None
        and link.reported_at is not None
        and now - link.reported_at < LOST_AFTER
        and number not in link.silent
        for other, link in links.items()
    )


# -- Losing a machine ------------------------------------------------------------------------------------------------


def _most_are_quiet(jobs: Iterable[ComputeJob], *, now: datetime) -> bool:
    """Whether most of these machines of a cluster went quiet together: that is Krater or the network, not one of them
    (as in `_judge`). One that never reported says nothing."""
    last = [max(job.instances, key=lambda row: row.attempt) for job in jobs if job.instances]
    heard_of = [
        now - row.last_heartbeat_at < LOST_AFTER
        for row in last
        if row.last_heartbeat_at is not None and (row.destroyed_at is None or now - row.destroyed_at < JUST_GONE)
    ]
    return bool(heard_of) and 2 * sum(heard_of) < len(heard_of)


def why_lost(session: Session, job: ComputeJob, *, now: datetime) -> str:
    """The `destroy_reason` of a cluster's machine that Krater hasn't heard for minutes."""
    others = [other for other in members_of(session, job.cluster) if other.id != job.id]
    return SITE_QUIET if _most_are_quiet(others, now=now) else MACHINE_LOST


def lose(session: Session, cluster: ComputeCluster, instance: ComputeInstance, why: str, *, now: datetime) -> None:
    """Give `instance` up: the scheduler ends its rental and finds another machine for its number."""
    if instance.destroy_requested_at is None:
        instance.destroy_requested_at, instance.destroy_reason = now, MACHINE_LOST
    _degrade(session, cluster, instance.job, why, now=now, instance=instance)


def _count_loss(session: Session, job: ComputeJob, why: str, *, now: datetime, instance=None) -> None:
    words = f"Machine {job.cluster_number} was lost: {why}. Krater looks for another one."
    last = instance or max(job.instances, key=lambda row: row.attempt, default=None)
    # An outage, or a stop of all compute that was taken back before all of them had left.
    blameless = last is not None and last.destroy_reason in (SITE_QUIET, interruptions.STOPPED_ALL)
    event(session, job, GONE_EVENT if blameless else LOST_EVENT, words, now=now, instance=instance)


def _degrade(
    session: Session, cluster: ComputeCluster, job: ComputeJob, why: str, *, now: datetime, instance=None
) -> None:
    number = job.cluster_number
    _count_loss(session, job, why, now=now, instance=instance)
    if _losses_since(session, cluster, now - LOSS_WINDOW) >= MAX_LOSSES:
        end(
            session,
            cluster,
            ComputeClusterState.FAILED,
            f"It lost machines {MAX_LOSSES} times within an hour, so Krater stopped it. What is in Krater's storage is "
            "kept.",
            now=now,
        )
        return
    first_loss = cluster.degraded_at is None
    _next_round(session, cluster, f"Machine {number} was lost. The others wait for another one.", now=now)
    cluster.state = ComputeClusterState.REPLACING
    cluster.degraded_at = cluster.degraded_at or now
    if first_loss and cluster.started_at is not None:
        _notice(session, cluster, AUDIT_LOST, number=number)
    session.flush()


def lost_by(session: Session, cluster: ComputeCluster, *, now: datetime) -> set[str]:
    """The machines that `cluster` lost lately: it gets one of them again only when no other is free."""
    return set(
        session.scalars(
            sa.select(ComputeInstance.provider_machine_id)
            .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
            .where(
                ComputeJob.cluster_id == cluster.id,
                ComputeInstance.destroy_reason == MACHINE_LOST,
                ComputeInstance.destroy_requested_at >= now - LOSS_WINDOW,
                ComputeInstance.provider_machine_id.is_not(None),
            )
        )
    )


def often_lost(session: Session, provider: str, *, now: datetime) -> set[str]:
    """The machines that clusters lost so often lately that they should get no more of their work."""
    return set(
        session.scalars(
            sa.select(ComputeInstance.provider_machine_id)
            .where(
                ComputeInstance.provider == provider,
                ComputeInstance.provider_machine_id.is_not(None),
                ComputeInstance.destroy_reason == MACHINE_LOST,
                ComputeInstance.destroy_requested_at >= now - BENCH_WINDOW,
            )
            .group_by(ComputeInstance.provider_machine_id)
            .having(sa.func.count() >= BENCH_LOSSES)
        )
    )


# -- The end -----------------------------------------------------------------------------------------------------------


def end(session: Session, cluster: ComputeCluster, state: ComputeClusterState, reason: str, *, now: datetime) -> None:
    """The cluster is over. Each machine still saves its results and its log, which may say why, and then reports its
    exit; `settle` ends those that don't."""
    cluster.state, cluster.state_reason, cluster.ended_at = state, reason, now
    cluster.degraded_at = cluster.held_machines = cluster.starts_by = None
    event(session, members_of(session, cluster)[0], "cluster_ended", reason, now=now, state=state.value)
    session.flush()
    for job in members_of(session, cluster):
        row = current(job)
        if job.state not in FINISHED_JOB_STATES and (row is None or row.runner_starts == 0):
            _finish_member(cluster, job, now=now)  # nothing of it ran, so there is nothing to save
    session.flush()


def _finish_member(
    cluster: ComputeCluster, job: ComputeJob, *, now: datetime, exit_code: int | None = None, reason: str | None = None
) -> None:
    job.state = ComputeJobState(cluster.state.value)
    job.state_reason = reason or cluster.state_reason
    job.exit_code = exit_code
    job.ended_at = now
    job.hold_cents = 0
    # The channel hears of the cluster, not of each machine (`Scheduler._notify_endings`).
    job.end_notified_at = job.end_notified_at or now


def machine_exited(
    session: Session,
    instance: ComputeInstance,
    exit_code: int,
    *,
    now: datetime,
    why: str | None = None,
    saved: dict[str, Any] | None = None,
) -> None:
    """The runner saved what it could (`saved`: `krater.services.saved_files`) and leaves. Before the cluster is over
    that means that its command never ran, or that this machine ends the job for another reason: `why`."""
    job = instance.job
    cluster = lock(session, job.cluster_id)
    session.refresh(job)
    if job.state not in ACTIVE_JOB_STATES:
        return
    if not cluster.is_final:
        why = why or f"it ended with code {exit_code} before the others"
        end(session, cluster, ComputeClusterState.FAILED, f"Machine {job.cluster_number}: {why}.", now=now)
    _finish_member(cluster, job, now=now, exit_code=exit_code)
    job.saved_files = saved
    trouble = saved_files.warning(job)
    event(
        session,
        job,
        "exited",
        f"Machine {job.cluster_number} ended. {trouble.text}"
        if trouble is not None
        else f"Machine {job.cluster_number} saved its results and ended.",
        now=now,
        instance=instance,
        exit_code=exit_code,
    )
    session.flush()
    _forget_addresses(session, cluster)


def _left_without_a_word(cluster: ComputeCluster, job: ComputeJob) -> bool:
    """Whether the machine ran the cluster's command to its end and never reported what it saved. One that the cluster
    had given up before its end isn't meant: the others went on without it."""
    last = max(job.instances, key=lambda row: row.attempt, default=None)
    if last is None or last.runner_starts == 0:
        return False
    return last.destroy_requested_at is None or last.destroy_requested_at >= cluster.ended_at


def _forget_addresses(session: Session, cluster: ComputeCluster) -> None:
    if cluster.is_final and all(job.state in FINISHED_JOB_STATES for job in members_of(session, cluster)):
        session.execute(sa.delete(ComputeClusterLink).where(ComputeClusterLink.cluster_id == cluster.id))


# -- The scheduler's side ----------------------------------------------------------------------------------------------


def unsettled(session: Session) -> list[uuid.UUID]:
    """The clusters that aren't over, or whose machines still save their results."""
    unfinished = sa.exists().where(
        ComputeJob.cluster_id == ComputeCluster.id, ComputeJob.state.not_in(FINISHED_JOB_STATES)
    )
    return list(
        session.scalars(
            sa.select(ComputeCluster.id)
            .where(sa.or_(ComputeCluster.ended_at.is_(None), unfinished))
            .order_by(ComputeCluster.created_at)
        )
    )


def settle(session: Session, cluster_id: uuid.UUID, *, now: datetime) -> None:
    """Bring a cluster in line with what the scheduler's watch found out about each of its machines."""
    cluster = lock(session, cluster_id)
    members = members_of(session, cluster)
    if cluster.is_final:
        for job in members:
            row = current(job)
            if job.state in FINISHED_JOB_STATES:
                continue
            if row is None or row.runner_starts == 0 or now - cluster.ended_at >= SAVE_LIMIT:
                _finish_member(cluster, job, now=now)
                if _left_without_a_word(cluster, job):
                    job.saved_files = saved_files.unknown(saved_files.SILENT)
        session.flush()
        _forget_addresses(session, cluster)
        return
    ended = next((job for job in members if job.state in FINISHED_JOB_STATES), None)
    if ended is not None:
        # The watch ended one machine for a reason that holds for all: a limit, a budget, an image that can't run.
        end(session, cluster, ComputeClusterState(ended.state.value), ended.state_reason or "It ended.", now=now)
        return
    spent = sum(job.spend_cents or 0 for job in members)
    if spend.over_cap(session, members, cluster.max_spend_cents):
        end(
            session,
            cluster,
            ComputeClusterState.FAILED,
            f"Stopped at its spend cap: its machines had cost ${spent / 100:,.2f} of its "
            f"${cluster.max_spend_cents / 100:,.2f}.",
            now=now,
        )
        return
    missing = [job for job in members if job.state is ComputeJobState.QUEUED]
    rows = [row for job in members if (row := current(job)) is not None]
    if (due := limits.cluster_due(session, rows, now=now)) is not None:
        end(session, cluster, ComputeClusterState.FAILED, f"Stopped at its {due.what}.", now=now)
        return
    if len(missing) == len(members):
        if cluster.state is not ComputeClusterState.QUEUED:
            # Compute was stopped, or the machines are needed: all saved and left together.
            _next_round(session, cluster, missing[0].state_reason or "Waiting for free machines.", now=now)
            cluster.state, cluster.degraded_at = ComputeClusterState.QUEUED, None
        return
    if cluster.state is ComputeClusterState.QUEUED:
        return  # its machines still save, or are being rented
    if any(row.stop_requested_at is not None or row.make_room_at is not None for row in rows):
        return  # Krater is stopping them all
    if missing and cluster.state is not ComputeClusterState.REPLACING:
        if _most_are_quiet((job for job in members if job not in missing), now=now):
            return  # the next passes show whether these are gone too, and then it isn't short of some, but stopped
        for job in missing[1:]:
            _count_loss(session, job, "its machine is gone", now=now)
        _degrade(session, cluster, missing[0], "its machine is gone", now=now)
    elif missing and now - cluster.degraded_at >= REPLACE_LIMIT:
        give_back(
            session,
            cluster,
            "No other machine came free within an hour, so it gave its machines back. It is first in line and goes on "
            "from its checkpoints.",
            now=now,
        )
    else:
        _judge(session, cluster, now=now)
    session.flush()


def give_back(session: Session, cluster: ComputeCluster, reason: str, *, now: datetime) -> None:
    """All its machines leave, and it goes on first in line. The cluster is locked."""
    members = members_of(session, cluster)
    for job in members:
        if (row := current(job)) is not None:
            row.make_room_at = now
        elif job.state is ComputeJobState.QUEUED:
            job.made_room_at = now  # as the others get when they have left
    cluster.state, cluster.state_reason = ComputeClusterState.QUEUED, reason
    event(session, members[0], "cluster_gave_up", reason, now=now)


def waits_for_machines(session: Session) -> bool:
    """Whether a cluster's machines get ready, so that the machines' agents should ask for work often."""
    starting = sa.select(ComputeCluster.id).where(ComputeCluster.state == ComputeClusterState.STARTING)
    return session.scalar(starting.limit(1)) is not None or in_motion(session)


def in_motion(session: Session) -> bool:
    """Whether a cluster waits for something the scheduler does, so that its next pass should come soon."""
    again = sa.and_(ComputeCluster.state == ComputeClusterState.STARTING, ComputeCluster.started_at.is_not(None))
    waiting = sa.select(ComputeCluster.id).where(sa.or_(ComputeCluster.state == ComputeClusterState.REPLACING, again))
    exists = ComputeInstance.state.not_in([ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED])
    leaving = sa.select(ComputeInstance.id).where(ComputeInstance.make_room_at.is_not(None), exists)
    lost = sa.select(ComputeInstance.id).where(ComputeInstance.destroy_reason == MACHINE_LOST, exists)
    return any(session.scalar(stmt.limit(1)) is not None for stmt in (waiting, leaving, lost))
