"""Where a cluster's checkpoints are and what follows (`krater.compute.cluster_copies`): by example, then with a model
of machines that save, copy, get lost and come back."""

from __future__ import annotations

import random

import pytest

from krater.compute.cluster_copies import (
    Held,
    holder_for,
    keep,
    next_copy,
    note_resume,
    plan,
    safe_steps,
    stored_everywhere,
    valid,
)


def held(steps=(), stored=(), copies=None, keeps=True) -> Held:
    return Held(frozenset(steps), frozenset(stored), copies or {}, keeps)


def test_a_copy_of_a_run_that_was_given_up_doesnt_count() -> None:
    resumes = note_resume(note_resume([], 1, None), 2, 90)
    assert resumes == [[1, -1], [2, 90]]
    assert valid(resumes, 1, 90) and not valid(resumes, 1, 100) and valid(resumes, 2, 100)
    # The list stays short: a later round from an older step says all that the ones before it said.
    assert note_resume(note_resume(resumes, 3, 150), 4, 80) == [[1, -1], [4, 80]]
    assert note_resume(resumes, 5, None) == [[5, -1]]


def test_the_newest_step_that_each_has_or_can_get() -> None:
    cluster = {
        1: held([10, 20, 30], copies={3: {20: 1, 30: 1}}),
        2: held(stored=[10, 20], copies={1: {30: 1}}),
        3: held([10], copies={2: {10: 1}}),
    }
    found = plan(cluster, [[1, -1]])
    assert found.step == 20  # nobody has machine 2's step 30
    assert found.fetch == [{"machine": 2, "step": 20, "from": 0}, {"machine": 3, "step": 20, "from": 1}]
    # What a machine has itself comes before what another one would have to send.
    cluster[2] = held(copies={2: {30: 1}})
    cluster[3] = held([30], copies={2: {30: 1}})
    assert plan(cluster, [[1, -1]]).fetch == [{"machine": 2, "step": 30, "from": 2}]
    assert plan({1: held([5]), 2: held()}, []).step is None


def test_a_copy_that_cant_be_had_is_given_up_after_three_tries() -> None:
    cluster = {1: held([10, 20], copies={2: {20: 1}}), 2: held(stored=[10]), 3: held([10, 20], copies={2: {20: 1}})}
    failed = [[2, 1]]
    assert plan(cluster, [], failed).fetch == [{"machine": 2, "step": 20, "from": 3}]
    failed = [[2, 1]] * 3 + [[2, 3]] * 2
    assert plan(cluster, [], failed).fetch == [{"machine": 2, "step": 20, "from": 3}]
    found = plan(cluster, [], [*failed, [2, 3]])
    assert found.step == 10 and found.fetch == [{"machine": 2, "step": 10, "from": 0}]


def test_all_copy_the_same_step_until_it_is_whole() -> None:
    cluster = {1: held([10, 20]), 2: held([10, 20], copies={1: {10: 1}})}
    assert next_copy(cluster, [], None) == 20 and next_copy(cluster, [], 10) == 10
    assert next_copy(cluster, [], 10, give_up=True) == 20
    cluster[1] = held([10, 20], copies={2: {10: 1}})
    assert next_copy(cluster, [], 10) == 20
    cluster = {1: held([20], copies={2: {20: 1}}), 2: held([20], copies={1: {20: 1}})}
    assert next_copy(cluster, [], 20) is None and safe_steps(cluster, []) == [20]
    # A job that deleted the step on one machine: the next one that all have.
    assert next_copy({1: held([20]), 2: held([10, 20])}, [], 10) == 20


def test_without_two_machines_that_have_room_nothing_is_copied() -> None:
    cluster = {1: held([10]), 2: held([10], keeps=False), 3: held([10], keeps=False)}
    assert holder_for(cluster, 2) == 1 and holder_for(cluster, 1) is None and next_copy(cluster, [], None) is None
    cluster[3] = held([10])
    assert [holder_for(cluster, n) for n in (1, 2, 3)] == [3, 3, 1]


def test_what_is_kept_is_whole_twice() -> None:
    cluster = {
        1: held([10, 20, 30], copies={2: {10: 1, 20: 1, 30: 1}}),
        2: held([10, 20, 30], stored=[30], copies={1: {10: 1, 20: 1}}),
    }
    assert keep(cluster, []) == [20, 10]
    assert safe_steps(cluster, []) == [20, 10]
    # Step 30 is whole without machine 1's copy, because that part is stored. Machine 2's copy must not make room.
    cluster[1] = held([10, 20, 30], stored=[30])
    assert safe_steps(cluster, []) == [30] and keep(cluster, []) == [30]


def test_what_all_have_in_storage() -> None:
    assert stored_everywhere({1: held(stored=[10, 20]), 2: held(stored=[10, 20, 30])}) == 20
    assert stored_everywhere({1: held([20], stored=[10]), 2: held(stored=[20])}) is None
    assert stored_everywhere({}) is None


class Model:
    """Machines with disks. Each step's content is the round in which it was saved, so that a mix of two runs shows."""

    def __init__(self, rng: random.Random, count: int) -> None:
        self.rng = rng
        self.numbers = list(range(1, count + 1))
        self.disks = [{} for _ in range(count + 2)]  # each: {(number, step): (round, content)}
        self.at = {n: n - 1 for n in self.numbers}  # number -> disk
        self.steps: dict[int, dict[int, int]] = {n: {} for n in self.numbers}  # in the job's folder: step -> content
        self.stored: dict[int, dict[int, int]] = {n: {} for n in self.numbers}
        self.round, self.resumes, self.target, self.next = 0, [], None, 10

    def held(self) -> dict[int, Held]:
        out = {}
        for n in self.numbers:
            copies: dict[int, dict[int, int]] = {}
            for (owner, step), (round_, _) in self.disks[self.at[n]].items():
                copies.setdefault(owner, {})[step] = round_
            out[n] = Held(frozenset(self.steps[n]), frozenset(self.stored[n]), copies, True)
        return out

    def start(self) -> int | None:
        self.round += 1
        found = plan(self.held(), self.resumes)
        for each in found.fetch:
            n, step = each["machine"], each["step"]
            if each["from"]:
                self.steps[n][step] = self.disks[self.at[each["from"]]][(n, step)][1]
            else:
                self.steps[n][step] = self.stored[n][step]
        at = -1 if found.step is None else found.step
        for n in self.numbers:
            self.steps[n] = {s: c for s, c in self.steps[n].items() if s <= at}
            self.stored[n] = {s: c for s, c in self.stored[n].items() if s <= at}
            disk = self.disks[self.at[n]]
            for key in [key for key in disk if key[1] > at]:
                del disk[key]
        self.resumes = note_resume(self.resumes, self.round, found.step)
        self.target, self.next = None, at + 10 if at > 0 else 10
        if found.step is not None:
            contents = {self.steps[n][found.step] for n in self.numbers}
            assert len(contents) == 1, "the machines go on from two different runs"
        return found.step

    def save(self) -> None:
        for n in self.numbers:
            self.steps[n][self.next] = self.round
            while len(self.steps[n]) > 3:
                del self.steps[n][min(self.steps[n])]
            if self.rng.random() < 0.2:
                self.stored[n][self.next] = self.round
                self.forget(n)
        self.next += 10

    def forget(self, n: int) -> None:
        """What `Syncer.stepsGiven` in Go deletes from storage after an upload."""
        before = stored_everywhere(self.held())
        whole = [s for s in self.stored[n] if s in self.steps[n]]
        if before is not None and whole:
            before = min(before, max(whole))
            self.stored[n] = {s: c for s, c in self.stored[n].items() if s >= before or s in self.steps[n]}

    def copy(self) -> None:
        held_ = self.held()
        self.target = next_copy(held_, self.resumes, self.target)
        kept = keep(held_, self.resumes)
        for n in self.numbers:
            if self.target is not None and self.rng.random() < 0.6:
                to = holder_for(held_, n)
                self.disks[self.at[to]][(n, self.target)] = (self.round, self.steps[n][self.target])
            if len(kept) == 2:
                disk = self.disks[self.at[n]]
                for key in [key for key in disk if key[1] < min(kept)]:
                    del disk[key]

    def stop(self, n: int) -> None:
        """It had time to keep its own."""
        for step in sorted(self.steps[n])[-3:]:
            self.disks[self.at[n]][(n, step)] = (self.round, self.steps[n][step])

    def spare(self) -> int:
        return self.rng.choice([i for i in range(len(self.disks)) if i not in self.at.values()])


@pytest.mark.parametrize("seed", range(400))
def test_no_loss_of_one_machine_costs_more_than_krater_says(seed) -> None:
    rng = random.Random(seed)
    model = Model(rng, rng.randint(2, 6))
    assert model.start() is None
    for _ in range(60):
        what = rng.random()
        if what < 0.45:
            model.save()
        elif what < 0.85:
            model.copy()
        elif what < 0.95:  # one machine is lost. Its disk may come back later, with whatever was on it
            safe = next(iter(safe_steps(model.held(), model.resumes)), None)
            n = rng.choice(model.numbers)
            if rng.random() < 0.5:
                model.stop(n)
            model.steps[n], model.at[n] = {}, model.spare()
            assert (model.start() or -1) >= (safe or -1)
        else:  # the window closes: all of them stop, and come back on any machines
            newest = max(set.intersection(*(set(s) for s in model.steps.values())), default=None)
            for n in model.numbers:
                model.stop(n)
                model.steps[n] = {}
            disks = list(model.at.values())
            rng.shuffle(disks)
            model.at = dict(zip(model.numbers, disks, strict=True))
            assert model.start() == newest


@pytest.mark.parametrize("seed", range(200))
def test_what_all_have_in_storage_outlives_any_number_of_machines(seed) -> None:
    rng = random.Random(seed)
    model = Model(rng, rng.randint(2, 4))
    model.start()
    best = -1  # what all had in storage at any time
    for _ in range(80):
        best = max(best, stored_everywhere(model.held()) or -1)
        what = rng.random()
        if what < 0.7:
            model.save()
        elif what < 0.9:
            model.copy()
        else:  # several are lost one after another, with their disks
            for n in rng.sample(model.numbers, rng.randint(1, len(model.numbers))):
                model.disks[model.at[n]].clear()
                model.steps[n], model.at[n] = {}, model.spare()
                model.disks[model.at[n]].clear()
            assert (model.start() or -1) >= best
