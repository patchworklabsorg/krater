"""`krater.storage.check_service` tells what breaks Krater from what is only good to know."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace

import httpx
import pytest

from krater.storage import check_service, places
from krater.storage.check_service import Check
from krater.storage.live import BUCKET_CORS_RULES
from krater.storage.types import MultipartUpload
from tests.storage import services

ORIGIN = "https://krater.example.org"


def _check(store, lines: list[str]) -> Check:
    settings = services.settings().model_copy(update={"s3_endpoint_url": store.client.meta.endpoint_url})
    settings = settings.model_copy(update={"s3_public_endpoint_url": settings.s3_endpoint_url})
    return Check(store, places.home(settings, places.GALLERY), ORIGIN, lines.append)


def test_a_size_that_is_not_kept_is_a_note(monkeypatch) -> None:
    """A service that takes anything on a signed link."""
    store, lines = services.store("new"), []
    check = Check(store, places.home(services.settings(), places.GALLERY), ORIGIN, lines.append)
    check.http = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    monkeypatch.setattr(store, "presign_put", lambda key, **signed: "https://storage.example.org/k")
    monkeypatch.setattr(store, "presign_upload_part", lambda key, **signed: "https://storage.example.org/k")
    check._one("size", lambda: check.refused_upload(100, b"x" * 200))
    check._one("part", check.refused_part)
    assert [line.split()[0] for line in lines] == ["note", "note"]
    assert check.failed == 0


@pytest.mark.parametrize(
    ("listing", "said"),
    [
        (lambda up, prefix, parts: [up], None),
        (lambda up, prefix, parts: [up] if parts else [], "only once it has a part"),
        (lambda up, prefix, parts: [] if prefix.endswith("/") else [up], "with its whole name, and not by its folder"),
        (lambda up, prefix, parts: [replace(up, upload_id="other")], "under another id than its own"),
        (lambda up, prefix, parts: [], "isn't listed, not even after 0 s"),
    ],
)
def test_how_a_service_lists_unfinished_uploads(monkeypatch, listing, said) -> None:
    store, lines = services.store("new"), []
    check = Check(store, places.home(services.settings(), places.GALLERY), ORIGIN, lines.append)
    check.http = httpx.Client(transport=httpx.MockTransport(_send))
    real = store.list_multipart_uploads

    def listed(prefix: str) -> list[MultipartUpload]:
        ups = [(up, store.last_part_at(up.key, upload_id=up.upload_id)) for up in real("")]
        return [out for up, part in ups for out in listing(up, prefix, part is not None)]

    monkeypatch.setattr(store, "list_multipart_uploads", listed)
    monkeypatch.setattr(check_service, "LISTING_WAIT_SECONDS", 0)
    check._one("unfinished", check.unfinished)
    assert check.failed == 0 and real("") == []
    if said is None:
        assert lines == ["ok    unfinished"]
    else:
        assert lines[0].startswith("note") and said in lines[0] and "lifecycle rule" in lines[0], lines


def _send(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"etag": services.send(str(request.url), request.read())})


@pytest.mark.live
@pytest.mark.parametrize("origin", [ORIGIN, "https://other.example.org"])
def test_a_real_service(origin) -> None:
    url = os.environ.get("STORAGE_LIVE_ENDPOINTS", "").split(",")[0]
    if not url:
        pytest.skip("needs an S3 server: set STORAGE_LIVE_ENDPOINTS")
    store, lines = services.store(f"test-{uuid.uuid4().hex[:12]}", url), []
    rules = [{**BUCKET_CORS_RULES[0], "AllowedOrigins": [origin]}]
    store.client.put_bucket_cors(Bucket=store.bucket, CORSConfiguration={"CORSRules": rules})
    failed = _check(store, lines).run()
    wrong = [line for line in lines if line.startswith("FAIL")]
    if origin == ORIGIN:
        assert (failed, wrong) == (0, [])
    else:
        assert failed == 1 and len(wrong) == 1 and f"a page of {ORIGIN}" in wrong[0], lines
    assert store.list_prefix("") == []
    services.remove(store)
