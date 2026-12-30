import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from krater.compute import stored_usage
from krater.storage.fake import FakeObjectStore

NOW = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)


def _store_with(project_id: uuid.UUID, *names: str) -> FakeObjectStore:
    store = FakeObjectStore()
    for name in names:
        store.put(f"projects/{project_id}/{name}", content_type="application/octet-stream", size_bytes=10)
    return store


def test_a_listing_is_reused_until_it_is_too_old() -> None:
    project_id = uuid.uuid4()
    store = _store_with(project_id, "a")
    first = stored_usage.cached_usage(store, project_id, now=NOW)
    store.put(f"projects/{project_id}/b", content_type="text/plain", size_bytes=5)

    reused = stored_usage.cached_usage(store, project_id, now=NOW + timedelta(seconds=59))
    fresh = stored_usage.cached_usage(store, project_id, now=NOW + timedelta(seconds=stored_usage.USAGE_CACHE_SECONDS))

    assert first == reused == (NOW, {f"projects/{project_id}/a": 10})
    assert fresh[0] == NOW + timedelta(seconds=stored_usage.USAGE_CACHE_SECONDS) and len(fresh[1]) == 2


def test_a_clock_going_back_lists_again() -> None:
    project_id = uuid.uuid4()
    store = _store_with(project_id, "a")
    stored_usage.cached_usage(store, project_id, now=NOW)
    assert stored_usage.cached_usage(store, project_id, now=NOW - timedelta(hours=1))[0] == NOW - timedelta(hours=1)


def test_a_request_that_began_before_the_listing_uses_it() -> None:
    project_id = uuid.uuid4()
    store = _store_with(project_id, "a")
    stored_usage.cached_usage(store, project_id, now=NOW)
    assert stored_usage.cached_usage(store, project_id, now=NOW - timedelta(seconds=1))[0] == NOW


class SlowStore(FakeObjectStore):
    """Its listings wait until the test lets them go on."""

    def __init__(self) -> None:
        super().__init__()
        self.listings, self.asked, self.go = 0, threading.Event(), threading.Event()

    def list_prefix(self, prefix):
        self.listings += 1
        self.asked.set()
        assert self.go.wait(10)
        return super().list_prefix(prefix)


def test_one_request_lists_again_and_the_others_go_on_meanwhile() -> None:
    project_id = uuid.uuid4()
    store = SlowStore()
    store.go.set()
    stored_usage.keep_listed(store, project_id, now=NOW)
    stored_usage.keep_listed(store, project_id, now=NOW + timedelta(seconds=299))
    assert store.listings == 1

    store.go.clear()
    store.asked.clear()
    later = NOW + timedelta(seconds=300)
    with ThreadPoolExecutor(1) as pool:
        lists = pool.submit(stored_usage.keep_listed, store, project_id, now=later)
        assert store.asked.wait(10)
        stored_usage.keep_listed(store, project_id, now=later)  # doesn't wait for it
        assert stored_usage.cached_usage(store, project_id, now=later)[0] == NOW
        store.go.set()
        lists.result(10)
    assert store.listings == 2
    assert stored_usage.cached_usage(store, project_id, now=later)[0] == later


def test_without_a_listing_all_wait_for_the_same_one() -> None:
    project_id = uuid.uuid4()
    store = SlowStore()
    with ThreadPoolExecutor(8) as pool:
        waiting = [pool.submit(stored_usage.keep_listed, store, project_id, now=NOW) for _ in range(8)]
        assert store.asked.wait(10)
        store.go.set()
        for each in waiting:
            each.result(10)
    assert store.listings == 1


def test_callers_get_a_copy() -> None:
    project_id = uuid.uuid4()
    store = _store_with(project_id, "a")
    _, sizes = stored_usage.cached_usage(store, project_id, now=NOW)
    sizes["projects/x"] = 99
    assert stored_usage.cached_usage(store, project_id, now=NOW)[1] == {f"projects/{project_id}/a": 10}


def test_forgotten_files_stop_counting_without_a_new_listing() -> None:
    project_id = uuid.uuid4()
    store = _store_with(project_id, "a", "b")
    stored_usage.cached_usage(store, project_id, now=NOW)

    stored_usage.forget_stored(store, project_id, [f"projects/{project_id}/a"])
    stored_usage.forget_stored(store, uuid.uuid4(), [f"projects/{project_id}/b"])  # another project: no effect

    assert stored_usage.cached_usage(store, project_id, now=NOW)[1] == {f"projects/{project_id}/b": 10}


def test_each_store_has_its_own_listings() -> None:
    project_id = uuid.uuid4()
    one, two = _store_with(project_id, "a"), _store_with(project_id, "a", "b")
    assert len(stored_usage.cached_usage(one, project_id, now=NOW)[1]) == 1
    assert len(stored_usage.cached_usage(two, project_id, now=NOW)[1]) == 2
