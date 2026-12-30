"""Which machines a cluster gets (`krater.compute.cluster_plan`): by example, then with thousands of made-up cases."""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime, timedelta

from krater.compute.cluster_plan import CLEARING, SHORT_JOB, Machine, Need, Work, may_use_held, place

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def work(priority: int = 3, *, ran: timedelta = 2 * HOUR, left: timedelta = 3 * HOUR, may_stop: bool = True) -> Work:
    return Work(uuid.uuid4(), priority, NOW - ran, NOW + left, may_stop)


def busy(name: str, *jobs: Work, site: str = "a") -> Machine:
    return Machine(name, site, jobs or (work(),))


def free(*names: str, site: str = "a") -> list[Machine]:
    return [Machine(name, site) for name in names]


def test_it_starts_on_all_its_machines_or_none() -> None:
    assert place(free("1", "2", "3", "4"), Need(3, 3), now=NOW).start == ("1", "2", "3")
    plan = place([*free("1", "2"), busy("3")], Need(3, 3), now=NOW)
    assert plan.start == () and plan.hold == ("1", "2", "3") and plan.ready == 2


def test_machines_of_two_sites_are_never_one_cluster() -> None:
    machines = [*free("1", "2", site="a"), *free("3", "4", site="b")]
    plan = place(machines, Need(3, 3), now=NOW)
    assert plan.start == () and plan.hold == () and plan.possible == 2
    assert place(machines, Need(1, 3, site="b"), now=NOW).start == ("3",)


def test_the_machines_that_come_free_first_are_held() -> None:
    late, soon = busy("late", work(left=9 * HOUR)), busy("soon", work(left=2 * HOUR))
    plan = place([*free("1"), late, soon], Need(2, 3), now=NOW)
    assert plan.hold == ("1", "soon") and plan.starts_by == NOW + 2 * HOUR + CLEARING and plan.stop == ()


def test_jobs_make_room_only_when_that_is_enough() -> None:
    machines = [*free("1"), busy("2"), busy("3", work(5))]
    assert place(machines, Need(3, 3, stop_jobs=True), now=NOW).stop == ()
    plan = place(machines, Need(2, 3, stop_jobs=True), now=NOW)
    assert plan.stop == (machines[1].work[0].job_id,) and plan.hold == ("1", "2")


def test_one_job_with_a_higher_priority_keeps_its_machine() -> None:
    shared = busy("1", work(1), work(4))
    assert place([shared], Need(1, 3, stop_jobs=True), now=NOW).stop == ()
    assert len(place([shared], Need(1, 4, stop_jobs=True), now=NOW).stop) == 2


def test_the_least_work_is_lost() -> None:
    old, new = busy("old", work(2, ran=9 * HOUR)), busy("new", work(2, ran=HOUR))
    high = busy("high", work(3, ran=timedelta(minutes=1)))
    assert place([old, new, high], Need(1, 3, stop_jobs=True), now=NOW).stop == (new.work[0].job_id,)


def test_jobs_that_only_began_or_were_stopped_often_stay() -> None:
    young, often = busy("1", work(ran=timedelta(minutes=30))), busy("2")
    need = Need(1, 3, stop_jobs=True, stop_after=HOUR, spare=frozenset({often.work[0].job_id}))
    assert place([young, often], need, now=NOW).stop == ()


def test_nothing_more_is_stopped_while_a_machine_clears() -> None:
    machines = [Machine("1", "a", clearing=True), busy("2")]
    plan = place(machines, Need(1, 3, stop_jobs=True), now=NOW)
    assert plan.stop == () and plan.hold == ("1",) and plan.starts_by == NOW + CLEARING


def test_short_jobs_use_held_machines() -> None:
    assert may_use_held(HOUR, NOW + 2 * HOUR, now=NOW)
    assert not may_use_held(HOUR, NOW + HOUR, now=NOW)
    assert not may_use_held(SHORT_JOB + timedelta(minutes=1), NOW + 99 * HOUR, now=NOW)
    assert not may_use_held(timedelta(minutes=1), None, now=NOW)


def test_random_sites_keep_every_promise() -> None:
    pick = random.Random(20261223)
    for _ in range(5000):
        machines = []
        for n in range(pick.randint(0, 18)):
            jobs = tuple(
                work(
                    pick.randint(1, 5),
                    ran=timedelta(minutes=pick.randint(0, 600)),
                    left=timedelta(minutes=pick.randint(-5, 9000)),
                    may_stop=pick.random() > 0.2,
                )
                for _ in range(pick.choice([0, 0, 1, 2]))
            )
            machines.append(Machine(f"m{n:02}", pick.choice("aab"), jobs, clearing=pick.random() < 0.15))
        need = Need(
            pick.randint(1, 15),
            pick.randint(1, 5),
            site=pick.choice([None, None, "a", "b"]),
            stop_jobs=pick.random() < 0.6,
            stop_after=timedelta(minutes=pick.choice([0, 60])),
        )
        plan = place(machines, need, now=NOW)
        by_id = {machine.id: machine for machine in machines}
        chosen = [by_id[name] for name in plan.start or plan.hold]

        assert len(plan.start) in (0, need.machines) and len(plan.hold) in (0, need.machines)
        assert not (plan.start and plan.hold) and not (plan.start and plan.stop)
        assert len({machine.site for machine in chosen}) <= 1
        assert need.site is None or all(machine.site == need.site for machine in chosen)
        assert all(by_id[name].free for name in plan.start)
        for site in {m.site for m in machines if need.site in (None, m.site)}:
            here = [m for m in machines if m.site == site]
            if sum(m.free for m in here) >= need.machines:
                assert plan.start, "it could have started"
            if len(here) >= need.machines:
                assert chosen, "it could have held machines"
        stopped = set(plan.stop)
        assert need.stop_jobs or not stopped
        for machine in machines:
            on_it = {job.job_id for job in machine.work}
            if on_it & stopped:
                assert on_it <= stopped and machine.id in plan.hold
                for job in machine.work:
                    assert job.may_stop and job.priority <= need.priority
                    assert NOW - job.running_since >= need.stop_after
        if stopped:  # and it is enough
            assert all({j.job_id for j in m.work} <= stopped for m in chosen)


def test_a_cluster_that_lost_several_keeps_what_there_is() -> None:
    machines = [*free("1"), busy("2")]
    assert place(machines, Need(3, 3, stop_jobs=True), now=NOW).hold == ()
    plan = place(machines, Need(3, 3, stop_jobs=True, keep_some=True), now=NOW)
    assert plan.hold == ("1", "2") and plan.stop == () and plan.starts_by is None  # stopping a job isn't enough
    plan = place(machines, Need(2, 3, stop_jobs=True, keep_some=True), now=NOW)
    assert plan.hold == ("1", "2") and len(plan.stop) == 1


def test_a_machine_with_a_job_that_stays_isnt_about_to_be_free() -> None:
    """One of its two jobs ended, and the other one may not be stopped."""
    half = Machine("half", "a", (work(5, left=99 * HOUR),), clearing=True)
    small = busy("small")
    plan = place([half, small], Need(2, 3, stop_jobs=True), now=NOW)
    assert plan.stop == ()  # it wouldn't be enough
    assert place([half, small], Need(1, 3, stop_jobs=True), now=NOW).hold == ("small",)
