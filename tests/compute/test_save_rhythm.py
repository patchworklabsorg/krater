"""A job's own rhythm of saves (`krater.compute.save_rhythm`): what its checkpoint warning waits for on top of the
upload interval."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from krater.compute import save_rhythm
from krater.services import compute_files
from krater.services.compute_files import JobFile

T = datetime(2026, 12, 30, 17, 0, tzinfo=UTC)
GB = 1_845_258_373  # one step of three layers


def at(minutes: float) -> datetime:
    return T + timedelta(minutes=minutes)


def _fresh(stored_at: float, now: float, gap: float | None) -> dict:
    files = [JobFile("checkpoints", "step-4/layer_049.pt", GB, at(stored_at))]
    return compute_files.checkpoint_freshness(
        files, every_minutes=10, running_since=at(19.6), now=at(now), gap_minutes=gap
    )


def test_a_cluster_machine_that_saves_every_20_minutes_is_not_warned_of_between_its_saves() -> None:
    """Machine 12 of smoke-c on 2026-12-30 (UTC): its command started at 17:19:38, a 3 KB state file went up at 17:29,
    step 4 at 17:39 and step 9 at 18:09. The old rule warned at 18:00."""
    since = at(19.6)
    first = [(at(29), 3228), (at(39), GB)]
    gap = save_rhythm.gap_minutes(first, since=since)
    assert 19 < gap < 20  # from its start: the state file is no save
    assert _fresh(39, 60, None)["overdue"] is True  # the old rule
    assert _fresh(39, 60, gap)["overdue"] is False
    assert _fresh(39, 60, gap)["gap_minutes"] == 19
    assert _fresh(39, 60 + 20, gap)["overdue"] is True  # it stopped saving after all

    later = [*first, (at(69), GB + 70)]
    assert save_rhythm.gap_minutes(later, since=since) == 30


def test_no_save_yet_leaves_the_upload_rule() -> None:
    assert save_rhythm.gap_minutes([], since=T) is None
    assert save_rhythm.gap_minutes([(at(5), 0)], since=T) is None
    assert save_rhythm.gap_minutes([(at(5), 10)], since=None) is None
    assert _fresh(39, 60, None)["gap_minutes"] is None


def test_one_save_uploaded_over_several_minutes_counts_once() -> None:
    uploads = [(at(10), GB), (at(11), GB), (at(12), GB), (at(42), GB), (at(43), GB)]
    assert save_rhythm.gap_minutes(uploads, since=T) == 31  # from the end of one to the end of the next


def test_one_slow_save_widens_the_gap_only_for_a_while() -> None:
    saves = [0, 10, 70, 80, 90, 100]
    uploads = [(at(m), GB) for m in saves]
    assert save_rhythm.gap_minutes(uploads[:4], since=T - timedelta(minutes=1)) == 60
    assert save_rhythm.gap_minutes(uploads, since=T - timedelta(minutes=1)) == 10


def test_small_files_count_when_they_are_all_there_is() -> None:
    uploads = [(at(m), 3000) for m in (10, 25, 40)]
    assert save_rhythm.gap_minutes(uploads, since=T) == 15


def test_a_learned_gap_has_a_limit() -> None:
    uploads = [(at(0), GB), (at(24 * 60), GB)]
    assert save_rhythm.gap_minutes(uploads, since=T - timedelta(minutes=1)) == save_rhythm.MAX_GAP_MINUTES
