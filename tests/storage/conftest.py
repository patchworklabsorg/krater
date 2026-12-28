from __future__ import annotations

import os
import uuid

import pytest

from krater.storage import move
from tests.storage import services

_REAL = [url for url in os.environ.get("STORAGE_LIVE_ENDPOINTS", "").split(",") if url]


@pytest.fixture(params=["memory", pytest.param("real", marks=pytest.mark.live)])
def two_services(request, monkeypatch: pytest.MonkeyPatch):
    """The old and the new service, each with an empty bucket. Big files begin at 1 MB, in parts of 5 MB."""
    monkeypatch.setattr(move, "WHOLE_BYTES", 1 << 20)
    monkeypatch.setattr(move, "PART_BYTES", 5 << 20)
    if request.param == "memory":
        yield services.store("old"), services.store("new")
        return
    if len(_REAL) < 2:
        pytest.skip("needs two S3 servers: set STORAGE_LIVE_ENDPOINTS=http://127.0.0.1:18333,http://127.0.0.1:18334")
    name = f"test-{uuid.uuid4().hex[:12]}"
    stores = tuple(services.store(name, url) for url in _REAL[:2])
    yield stores
    for store in stores:
        services.remove(store)
