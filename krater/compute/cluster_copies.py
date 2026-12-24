"""Where a cluster's checkpoints are, and what follows from it (docs/compute/clusters.md "Copies on another machine"):
the step that all go on from, who gets it from whom, what is copied next, and what must stay. Nothing here reads the
database or a clock.

**A copy of a run that was given up.** After a loss the cluster goes on from an older step, and writes the steps after
it again. A machine that was away then still has the old ones. So a copy says in which round it was taken, and it counts
only if every round since then went on from that step or a later one (`valid`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

#: In `resumes`: a round that started from the beginning.
BEGINNING = -1
#: How often a machine may fail to get its copy from another one before Krater goes on without that one.
FETCH_TRIES = 3
#: Where a step comes from when no machine has it: Krater's storage.
STORAGE = 0


@dataclass(frozen=True)
class Held:
    """The finished steps that one machine has, and what it may keep for others."""

    steps: frozenset[int] = frozenset()
    #: Of its own number, in Krater's storage.
    stored: frozenset[int] = frozenset()
    #: Copies outside its job, also of its own number: number -> step -> the round in which it was taken.
    copies: Mapping[int, Mapping[int, int]] = field(default_factory=dict)
    keeps: bool = False


Cluster = Mapping[int, Held]
#: `[round, step]` for each round that started, oldest first.
Resumes = Sequence[Sequence[int]]


def note_resume(resumes: Resumes, round_: int, step: int | None) -> list[list[int]]:
    """With this round added. One that a later round makes irrelevant is left out, so the list stays short."""
    at = BEGINNING if step is None else step
    return [[r, s] for r, s in resumes if s < at] + [[round_, at]]


def valid(resumes: Resumes, round_: int, step: int) -> bool:
    return all(r <= round_ or step <= s for r, s in resumes)


def machines_with(held: Cluster, resumes: Resumes, number: int, step: int) -> set[int]:
    """The machines that have this step of `number`'s."""
    found = {number} if step in held[number].steps else set()
    for holder, has in held.items():
        round_ = has.copies.get(number, {}).get(step)
        if round_ is not None and valid(resumes, round_, step):
            found.add(holder)
    return found


def _steps_of(held: Cluster, number: int) -> set[int]:
    own = held[number]
    return {*own.steps, *own.stored, *(step for has in held.values() for step in has.copies.get(number, {}))}


def _common(held: Cluster) -> list[int]:
    """The steps that every number has somewhere, newest first."""
    each = [_steps_of(held, number) for number in held]
    return sorted(set.intersection(*each), reverse=True) if each else []


@dataclass(frozen=True)
class Plan:
    #: `None`: from the beginning.
    step: int | None
    #: `{"machine", "step", "from"}` for each machine that must get it first.
    fetch: list[dict[str, int]]


def plan(held: Cluster, resumes: Resumes, failed: Iterable[Sequence[int]] = ()) -> Plan:
    """The newest step that every machine has or can get. `failed` has a `[number, holder]` for each time that a copy
    didn't reach its machine."""
    tries = Counter(tuple(each) for each in failed)
    for step in _common(held):
        fetch, busy = [], Counter()
        for number in sorted(held):
            if step in held[number].steps:
                continue
            sources = [
                holder for holder in machines_with(held, resumes, number, step) if tries[(number, holder)] < FETCH_TRIES
            ]
            if sources:
                # Its own copy; else the one that failed least, from the machine that has the fewest to send.
                source = min(sources, key=lambda m: (tries[(number, m)], m != number, busy[m], m))
            elif step in held[number].stored:
                source = STORAGE
            else:
                break
            busy[source] += source != number
            fetch.append({"machine": number, "step": step, "from": source})
        else:
            return Plan(step, fetch)
    return Plan(None, [])


def safe_steps(held: Cluster, resumes: Resumes) -> list[int]:
    """The steps that are still whole when any one machine is lost, newest first."""
    return [
        step
        for step in _common(held)
        if all(step in held[n].stored or len(machines_with(held, resumes, n, step)) > 1 for n in held)
    ]


def _on_two(held: Cluster, resumes: Resumes, step: int) -> bool:
    return all(len(machines_with(held, resumes, number, step)) > 1 for number in held)


def keep(held: Cluster, resumes: Resumes) -> list[int]:
    """The two newest steps that are on two machines for every number. Only what is older than both may go. Before them,
    a newer step that is whole without any one machine only because parts of it are stored: a machine with a full folder
    makes room by removing what isn't named here."""
    copied = [step for step in _common(held) if _on_two(held, resumes, step)][:2]
    return [step for step in safe_steps(held, resumes)[:1] if step not in copied] + copied


def stored_everywhere(held: Cluster) -> int | None:
    """The newest step that every number has in storage. All can go on from it whatever machines are lost, so no machine
    deletes it, or a later one, before there is a newer one."""
    return max(set.intersection(*(set(has.stored) for has in held.values())), default=None) if held else None


def next_copy(held: Cluster, resumes: Resumes, now: int | None, *, give_up: bool = False) -> int | None:
    """The step that all machines should copy now: one at a time and the same for all, else machines that save often
    would each copy other steps and no step would ever be whole. `now` is the one that they copy, until all have or
    `give_up`."""
    if not all(holder_for(held, number) for number in held):
        return None
    everywhere = set.intersection(*(set(has.steps) for has in held.values())) if held else set()
    if now in everywhere and not give_up and not _on_two(held, resumes, now):
        return now
    newest = max(everywhere, default=None)
    return newest if newest is not None and not _on_two(held, resumes, newest) else None


def holder_for(held: Cluster, number: int) -> int | None:
    """The machine that keeps `number`'s copies: the next one that can."""
    others = [n for n in sorted(held) if n != number and held[n].keeps]
    return next((n for n in others if n > number), others[0] if others else None)
