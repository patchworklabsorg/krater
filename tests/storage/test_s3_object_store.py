"""`S3ObjectStore` against fake boto3 clients: presign shapes via real (local, no-network) SigV4 signing,
and `head`/`read_prefix`/`delete` against `botocore.stub.Stubber` for the calls that actually hit the wire.
"""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import boto3
import pytest
from botocore import UNSIGNED
from botocore.awsrequest import AWSResponse
from botocore.client import Config as BotoConfig
from botocore.exceptions import EndpointConnectionError
from botocore.response import StreamingBody
from botocore.stub import Stubber

from krater.config import Settings
from krater.storage.errors import StorageUnavailableError
from krater.storage.live import BUCKET_CORS_RULES, S3ObjectStore

_BOTO_CONFIG = BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"})


def _settings() -> Settings:
    return Settings(
        s3_mode="live",
        s3_endpoint_url="http://internal-storage:8333",
        s3_public_endpoint_url="https://public-storage.example.com",
        s3_bucket="krater-screenshots",
        s3_region="us-east-1",
        s3_access_key_id="AKIAFAKEACCESSKEY",
        s3_secret_access_key="fake-secret-key",
    )


def _client(endpoint: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="AKIAFAKEACCESSKEY",
        aws_secret_access_key="fake-secret-key",
        config=_BOTO_CONFIG,
    )


@pytest.fixture
def clients():
    settings = _settings()
    internal = _client(settings.s3_endpoint_url)
    public = _client(settings.s3_public_endpoint_url)
    return settings, internal, public


def _decode_policy(fields: dict[str, str]) -> dict:
    return json.loads(base64.b64decode(fields["policy"]))


# --------------------------------------------------------------------------------------------------
# Presign: pure local SigV4 signing, no network -- Stubber not needed/applicable.
# --------------------------------------------------------------------------------------------------


def test_presign_upload_targets_the_public_endpoint_and_pins_type_and_size(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    post = store.presign_upload("projects/p/r/x.png", content_type="image/png", max_bytes=5 * 1024 * 1024)

    assert post.url.startswith(settings.s3_public_endpoint_url)
    assert post.fields["Content-Type"] == "image/png"
    assert post.fields["key"] == "projects/p/r/x.png"
    assert "x-amz-signature" in post.fields

    policy = _decode_policy(post.fields)
    conditions = policy["conditions"]
    assert {"Content-Type": "image/png"} in conditions
    assert ["content-length-range", 1, 5 * 1024 * 1024] in conditions


def test_presign_download_targets_the_public_endpoint(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    url = store.presign_download("projects/p/r/x.png", expires=3600)

    assert url.startswith(settings.s3_public_endpoint_url)
    assert "projects/p/r/x.png" in url
    assert "X-Amz-Signature" in url


# --------------------------------------------------------------------------------------------------
# head / read_prefix / delete: real API calls, against the *internal* client -- stubbed.
# --------------------------------------------------------------------------------------------------


def test_head_returns_object_meta(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_response(
            "head_object",
            {"ContentLength": 2048, "ContentType": "image/png"},
            {"Bucket": settings.s3_bucket, "Key": "k"},
        )
        meta = store.head("k")

    assert meta is not None
    assert meta.size_bytes == 2048
    assert meta.content_type == "image/png"


def test_head_returns_none_for_a_missing_object(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error(
            "head_object",
            service_error_code="404",
            http_status_code=404,
            expected_params={"Bucket": settings.s3_bucket, "Key": "missing"},
        )
        meta = store.head("missing")

    assert meta is None


def test_head_raises_storage_unavailable_on_a_real_failure(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("head_object", service_error_code="500", http_status_code=500)
        with pytest.raises(StorageUnavailableError):
            store.head("k")


def test_read_prefix_returns_the_ranged_bytes(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    body = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00\x00\x00\x00\x00"

    with Stubber(internal) as stubber:
        stubber.add_response(
            "get_object",
            {"Body": StreamingBody(io.BytesIO(body), len(body))},
            {"Bucket": settings.s3_bucket, "Key": "k", "Range": "bytes=0-15"},
        )
        prefix = store.read_prefix("k", 16)

    assert prefix == body


def test_read_prefix_returns_none_for_a_missing_object(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        assert store.read_prefix("missing", 16) is None


def test_read_prefix_returns_empty_bytes_for_an_out_of_range_request(clients) -> None:
    """A shorter-than-requested (including empty) object: not an error, just fewer bytes."""
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("get_object", service_error_code="InvalidRange", http_status_code=416)
        assert store.read_prefix("short", 16) == b""


def test_read_prefix_raises_storage_unavailable_on_a_real_failure(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("get_object", service_error_code="500", http_status_code=500)
        with pytest.raises(StorageUnavailableError):
            store.read_prefix("k", 16)


def test_delete_calls_the_internal_client(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_response("delete_object", {}, {"Bucket": settings.s3_bucket, "Key": "k"})
        store.delete("k")  # no exception


def test_delete_raises_storage_unavailable_on_failure(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("delete_object", service_error_code="500", http_status_code=500)
        with pytest.raises(StorageUnavailableError):
            store.delete("k")


# --------------------------------------------------------------------------------------------------
# ensure_bucket: deploy-time setup run by the `migrate` service.


def _expect_cors(stubber: Stubber, bucket: str) -> None:
    stubber.add_response(
        "put_bucket_cors", {}, {"Bucket": bucket, "CORSConfiguration": {"CORSRules": BUCKET_CORS_RULES}}
    )


def test_ensure_bucket_creates_a_missing_bucket_and_sets_cors(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("head_bucket", service_error_code="404", http_status_code=404)
        stubber.add_response("create_bucket", {}, {"Bucket": settings.s3_bucket})
        _expect_cors(stubber, settings.s3_bucket)
        store.ensure_bucket()
        stubber.assert_no_pending_responses()


def test_ensure_bucket_leaves_an_existing_bucket_and_reapplies_cors(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_response("head_bucket", {}, {"Bucket": settings.s3_bucket})
        _expect_cors(stubber, settings.s3_bucket)
        store.ensure_bucket()
        stubber.assert_no_pending_responses()


def test_ensure_bucket_tolerates_a_create_race(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("head_bucket", service_error_code="404", http_status_code=404)
        stubber.add_client_error("create_bucket", service_error_code="BucketAlreadyOwnedByYou", http_status_code=409)
        _expect_cors(stubber, settings.s3_bucket)
        store.ensure_bucket()
        stubber.assert_no_pending_responses()


def test_ensure_bucket_raises_storage_unavailable_on_failure(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    with Stubber(internal) as stubber:
        stubber.add_client_error("head_bucket", service_error_code="500", http_status_code=500)
        with pytest.raises(StorageUnavailableError):
            store.ensure_bucket()


# --------------------------------------------------------------------------------------------------
# Machine uploads: presigned PUTs and multipart parts, signed for the public endpoint.
# --------------------------------------------------------------------------------------------------


def test_presign_put_and_upload_part_target_the_public_endpoint_and_the_right_bucket(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, bucket="krater-compute", internal_client=internal, public_client=public)

    put = store.presign_put("projects/p/jobs/j/checkpoints/step.pt", content_length=5, expires=600)
    part = store.presign_upload_part(
        "projects/p/jobs/j/checkpoints/big.pt", upload_id="u1", part_number=3, content_length=7
    )

    assert put.startswith("https://public-storage.example.com/krater-compute/projects/p/jobs/j/checkpoints/step.pt?")
    assert "X-Amz-Expires=600" in put
    assert "/krater-compute/projects/p/jobs/j/checkpoints/big.pt?" in part
    assert "uploadId=u1" in part and "partNumber=3" in part


def test_list_prefix_and_multipart_round_trip(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, bucket="krater-compute", internal_client=internal, public_client=public)
    with Stubber(internal) as stub:
        stub.add_response(
            "list_objects_v2",
            {"Contents": [{"Key": "p/a.pt", "Size": 10}, {"Key": "p/b.pt", "Size": 20}], "IsTruncated": False},
            {"Bucket": "krater-compute", "Prefix": "p/"},
        )
        stub.add_response(
            "create_multipart_upload", {"UploadId": "u9"}, {"Bucket": "krater-compute", "Key": "p/big.pt"}
        )
        stub.add_response(
            "complete_multipart_upload",
            {},
            {
                "Bucket": "krater-compute",
                "Key": "p/big.pt",
                "UploadId": "u9",
                "MultipartUpload": {"Parts": [{"PartNumber": 1, "ETag": '"a"'}, {"PartNumber": 2, "ETag": '"b"'}]},
            },
        )

        listed = store.list_prefix("p/")
        upload_id = store.create_multipart_upload("p/big.pt")
        store.complete_multipart_upload("p/big.pt", upload_id=upload_id, parts=[(2, '"b"'), (1, '"a"')])

    assert [(o.key, o.size_bytes) for o in listed] == [("p/a.pt", 10), ("p/b.pt", 20)]
    assert upload_id == "u9"


def test_when_the_newest_part_of_an_upload_arrived(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, bucket="krater-compute", internal_client=internal, public_client=public)
    asked = {"Bucket": "krater-compute", "Key": "k", "UploadId": "u"}
    first, second = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
    with Stubber(internal) as stub:
        parts = [{"PartNumber": 1, "LastModified": second}, {"PartNumber": 2, "LastModified": first}]
        stub.add_response("list_parts", {"Parts": parts, "IsTruncated": False}, asked)
        stub.add_response("list_parts", {"IsTruncated": False}, asked)
        stub.add_client_error("list_parts", "NoSuchUpload")
        assert [store.last_part_at("k", upload_id="u") for _ in range(3)] == [second, None, None]


def test_presigned_puts_and_parts_sign_their_content_length(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, bucket="krater-compute", internal_client=internal, public_client=public)

    put = store.presign_put("k", content_length=1234)
    part = store.presign_upload_part("k", upload_id="u", part_number=1, content_length=99)

    assert "content-length" in put.split("X-Amz-SignedHeaders=")[1].split("&")[0]
    assert "content-length" in part.split("X-Amz-SignedHeaders=")[1].split("&")[0]


def test_list_and_abort_multipart_uploads(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, bucket="krater-compute", internal_client=internal, public_client=public)
    with Stubber(internal) as stub:
        # SeaweedFS 4.47 lists only Key and UploadId (no Initiated).
        stub.add_response(
            "list_multipart_uploads",
            {"Uploads": [{"Key": "projects/a/old", "UploadId": "u1"}], "IsTruncated": False},
            {"Bucket": "krater-compute", "Prefix": "projects/"},
        )
        stub.add_response(
            "abort_multipart_upload", {}, {"Bucket": "krater-compute", "Key": "projects/a/old", "UploadId": "u1"}
        )

        uploads = store.list_multipart_uploads("projects/")
        store.abort_multipart_upload("projects/a/old", upload_id="u1")

    assert [(u.key, u.upload_id, u.initiated) for u in uploads] == [("projects/a/old", "u1", None)]


def test_an_upload_that_is_gone_already_counts_as_aborted(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    with Stubber(internal) as stub:
        stub.add_client_error("abort_multipart_upload", "NoSuchUpload", http_status_code=404)
        store.abort_multipart_upload("k", upload_id="u")
        stub.add_client_error("abort_multipart_upload", "NoSuchBucket", http_status_code=404)
        with pytest.raises(StorageUnavailableError):
            store.abort_multipart_upload("k", upload_id="u")


def test_the_quick_store_gives_up_soon_and_changes_no_other_call() -> None:
    settings = Settings(
        s3_endpoint_url="http://internal-storage:8333",
        s3_public_endpoint_url="http://localhost:8333",
        s3_access_key_id="a",
        s3_secret_access_key="b",
    )
    store = S3ObjectStore(settings, bucket="krater-compute")
    before = store._internal.meta.config

    quick = store.quick()

    config = quick._internal.meta.config
    assert (config.connect_timeout, config.read_timeout) == (3, 15)
    assert config.retries["total_max_attempts"] == 2
    assert (config.signature_version, config.s3["addressing_style"]) == ("s3v4", "path")
    assert quick._bucket == "krater-compute" and quick._internal.meta.endpoint_url == settings.s3_endpoint_url
    assert store._internal.meta.config is before and before.read_timeout == 60


def test_a_connection_failure_is_a_storage_error(clients, monkeypatch) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)

    def down(*args, **kwargs):
        raise EndpointConnectionError(endpoint_url="http://internal-storage:8333")

    monkeypatch.setattr(internal, "_make_api_call", down)

    def stream() -> None:
        with store.open_stream("k"):
            pass

    for call in (
        lambda: store.head("k"),
        lambda: store.read_prefix("k", 10),
        lambda: store.read_tail("k", 10),
        lambda: store.upload_file("k", __file__),
        lambda: store.list_prefix("k"),
        lambda: store.list_multipart_uploads("k"),
        lambda: store.abort_multipart_upload("k", upload_id="u"),
        lambda: store.refuses_anonymous_reads("k"),
        lambda: store.ensure_exists(),
        lambda: store.delete("k"),
        lambda: store.put_bytes("k", b""),
        lambda: store.put_stream("k", io.BytesIO(b"x"), size_bytes=1),
        stream,
    ):
        with pytest.raises(StorageUnavailableError):
            call()


def test_a_body_that_fails_partway_is_a_storage_error(clients, monkeypatch) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    short = StreamingBody(io.BytesIO(b"abc"), content_length=10)
    monkeypatch.setattr(internal, "_make_api_call", lambda *args, **kwargs: {"Body": short})

    with pytest.raises(StorageUnavailableError), store.open_stream("k") as body:
        while body.read(2):
            pass


# --------------------------------------------------------------------------------------------------
# The check that the bucket is private, before an image's SIF goes in it.
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("status", "private"), [(403, True), (401, True), (200, False), (404, None), (503, None)])
def test_refuses_anonymous_reads(clients, status, private) -> None:
    settings, internal, public = clients
    anonymous = _client(settings.s3_endpoint_url)
    store = S3ObjectStore(settings, internal_client=internal, public_client=public, anonymous_clients=[anonymous])
    asked = {"Bucket": "krater-screenshots", "Key": "images/privacy-check"}
    with Stubber(internal) as inside, Stubber(anonymous) as outside:
        inside.add_response("put_object", {}, {**asked, "Body": b"", "ContentType": "application/octet-stream"})
        if status == 200:
            outside.add_response("get_object", {"Body": StreamingBody(io.BytesIO(b""), 0)}, asked)
        else:
            outside.add_client_error("get_object", http_status_code=status, expected_params=asked)
        if private is None:  # it can't tell, so the import must not go on
            with pytest.raises(StorageUnavailableError):
                store.refuses_anonymous_reads("images/privacy-check")
        else:
            assert store.refuses_anonymous_reads("images/privacy-check") is private


def test_the_public_address_must_refuse_too(clients) -> None:
    settings, internal, public = clients
    inner, outer = _client(settings.s3_endpoint_url), _client(settings.s3_public_endpoint_url)
    store = S3ObjectStore(settings, internal_client=internal, public_client=public, anonymous_clients=[inner, outer])
    with Stubber(internal) as inside, Stubber(inner) as first, Stubber(outer) as second:
        inside.add_response("put_object", {})
        first.add_client_error("get_object", http_status_code=403)
        second.add_response("get_object", {"Body": StreamingBody(io.BytesIO(b""), 0)})  # a proxy that serves it
        assert store.refuses_anonymous_reads("images/privacy-check") is False


def test_the_privacy_check_asks_both_addresses_without_a_login() -> None:
    asked = S3ObjectStore(_settings())._anonymous
    assert {client.meta.endpoint_url for client in asked} == {
        "http://internal-storage:8333",
        "https://public-storage.example.com",
    }
    assert all(client.meta.config.signature_version is UNSIGNED for client in asked)
    local = _settings().model_copy(update={"s3_public_endpoint_url": "http://localhost:8333"})
    assert [client.meta.endpoint_url for client in S3ObjectStore(local)._anonymous] == ["http://internal-storage:8333"]


@pytest.mark.parametrize("hosted", [False, True])
def test_behind_the_egress_proxy_https_goes_through_it(hosted) -> None:
    """The import worker has no other way to a hosted service, which has one address for everyone."""
    settings = _settings().model_copy(update={"compute_image_egress_proxy": "http://egress-proxy:3128"})
    if hosted:
        settings = settings.model_copy(update={"s3_endpoint_url": settings.s3_public_endpoint_url})
    store = S3ObjectStore(settings)
    # botocore uses it for addresses of that scheme only.
    clients = [*store._anonymous, store._internal, store._public]
    assert len(clients) == (3 if hosted else 4)
    assert all(client.meta.config.proxies == {"https": "http://egress-proxy:3128"} for client in clients)


@pytest.mark.parametrize("read", ["read_prefix", "read_tail"])
def test_a_connection_that_breaks_in_the_body_is_a_storage_error(clients, monkeypatch, read) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    # Ten bytes were promised, and three came.
    cut_off = {"Body": StreamingBody(io.BytesIO(b"abc"), 10)}
    monkeypatch.setattr(internal, "_make_api_call", lambda *args, **kwargs: cut_off)
    with pytest.raises(StorageUnavailableError):
        getattr(store, read)("k", 10)


def test_a_range_is_read_from_its_start_on(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    with Stubber(internal) as stub:
        body = StreamingBody(io.BytesIO(b"abc"), 3)
        asked = {"Bucket": "krater-screenshots", "Key": "k", "Range": "bytes=700-702"}
        stub.add_response("get_object", {"Body": body}, asked)
        assert store.read_range("k", 700, 3) == b"abc"


def test_iter_bytes_reads_in_pieces_and_names_a_missing_object(clients) -> None:
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    content = b"x" * ((1 << 20) + 5)
    with Stubber(internal) as stub:
        body = StreamingBody(io.BytesIO(content), len(content))
        stub.add_response("get_object", {"Body": body}, {"Bucket": "krater-screenshots", "Key": "k"})
        assert [len(piece) for piece in store.iter_bytes("k")] == [1 << 20, 5]
        stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
        with pytest.raises(StorageUnavailableError):
            list(store.iter_bytes("k"))


def test_uploads_carry_no_checksum_of_boto3s_own() -> None:
    """R2 refuses some of those headers."""
    sent = []
    store = S3ObjectStore(_settings())

    def keep(request, **_) -> AWSResponse:
        sent.append(request.headers)
        return AWSResponse(request.url, 200, {}, SimpleNamespace(stream=lambda: iter([b""])))

    store._internal.meta.events.register("before-send.s3", keep)
    store._public.meta.events.register("before-send.s3", keep)
    store.put_bytes("k", b"x")
    assert sent and not [name for name in sent[0] if "checksum" in name.lower()]


@pytest.mark.parametrize("there", [True, False])
def test_a_bad_request_is_a_refusal_only_if_a_login_reads_the_object(clients, there) -> None:
    """R2 answers 400 to a request without a login."""
    settings, internal, public = clients
    anonymous = _client(settings.s3_endpoint_url)
    store = S3ObjectStore(settings, internal_client=internal, public_client=public, anonymous_clients=[anonymous])

    with Stubber(internal) as stubber, Stubber(anonymous) as stranger:
        stubber.add_response("put_object", {})
        stranger.add_client_error("get_object", service_error_code="InvalidArgument", http_status_code=400)
        if there:
            stubber.add_response("head_object", {"ContentLength": 0})
            assert store.refuses_anonymous_reads("k")
        else:
            stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
            with pytest.raises(StorageUnavailableError):
                store.refuses_anonymous_reads("k")


def test_the_access_check_asks_nothing_of_the_bucket_itself(clients) -> None:
    """A login for a hosted bucket may read and write files, and can't ask for the bucket or change it."""
    settings, internal, public = clients
    store = S3ObjectStore(settings, internal_client=internal, public_client=public)
    here = {"Bucket": settings.s3_bucket, "Key": "setup-check"}
    with Stubber(internal) as stubber:
        stubber.add_response("put_object", {})
        stubber.add_response("delete_object", {}, here)
        store.check_access()
        stubber.add_client_error("put_object", service_error_code="NoSuchBucket", http_status_code=404)
        with pytest.raises(StorageUnavailableError, match="NoSuchBucket"):
            store.check_access()
