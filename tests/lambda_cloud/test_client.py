"""`LambdaClient` against `FakeLambda` (docs/compute/lambda.md): request shapes, offers, every status, errors and
settings."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from krater import lambda_cloud
from krater.config import Settings
from krater.lambda_cloud import build_lambda_client
from krater.lambda_cloud.client import LambdaClient
from krater.lambda_cloud.errors import LambdaRateLimitedError, LambdaRequestFailedError, LambdaUnavailableError
from krater.lambda_cloud.fake import FAKE_API_KEY, FAKE_SSH_KEY, FakeLambda
from krater.lambda_cloud.types import LaunchRequest, canonical_gpu, phase_for
from krater.providers import Phase, gpus
from krater.providers.types import OfferQuery

A10 = "gpu_1x_a10@us-east-1"
SECRET_ENV = "runner-token-9a8b7c6d"


@pytest.fixture
def fake() -> FakeLambda:
    return FakeLambda()


@pytest.fixture
def client(fake: FakeLambda) -> LambdaClient:
    return fake.client()


def _request(label: str = "krater-test-00001-", **changes) -> LaunchRequest:
    values = {"label": label, "user_data": f"#cloud-config\n# KRATER_JOB_TOKEN={SECRET_ENV}\n"}
    values.update(changes)
    return LaunchRequest(**values)


def _calls(fake: FakeLambda, method: str, path: str) -> list:
    return [r for r in fake.requests if r[0] == method and r[1] == path]


def _active(fake: FakeLambda, client: LambdaClient, label: str = "krater-test-00001-") -> str:
    instance_id = client.create_instance(A10, _request(label))
    fake.settle()
    return instance_id


# -- Request shapes ----------------------------------------------------------------------------------------------


def test_launch_sends_type_region_one_key_the_label_and_the_user_data(fake: FakeLambda, client: LambdaClient) -> None:
    request = _request()

    instance_id = client.create_instance(A10, request)

    (launch,) = _calls(fake, "POST", "/api/v1/instance-operations/launch")
    assert launch[2] == {
        "region_name": "us-east-1",
        "instance_type_name": "gpu_1x_a10",
        "ssh_key_names": [FAKE_SSH_KEY],
        "name": "krater-test-00001-",
        "user_data": request.user_data,
        "tags": [{"key": "krater-label", "value": "krater-test-00001-"}],
    }
    assert fake.instances[instance_id].name == "krater-test-00001-"


def test_launch_names_an_image_and_firewall_rulesets_when_given(fake: FakeLambda, client: LambdaClient) -> None:
    client.create_instance(A10, _request(image={"family": "lambda-stack-22-04"}, firewall_ruleset_ids=("fw1",)))

    (launch,) = _calls(fake, "POST", "/api/v1/instance-operations/launch")
    assert launch[2]["image"] == {"family": "lambda-stack-22-04"}
    assert launch[2]["firewall_rulesets"] == [{"id": "fw1"}]


def test_a_label_lambda_cant_name_or_too_much_user_data_is_refused_before_lambda(
    fake: FakeLambda, client: LambdaClient
) -> None:
    with pytest.raises(ValueError):
        client.create_instance(A10, _request("k" * 65))
    with pytest.raises(ValueError):
        client.create_instance(A10, _request(user_data="x" * 1_000_001))
    with pytest.raises(ValueError):
        client.create_instance("gpu_1x_a10", _request())
    assert fake.requests == []


def test_terminate_sends_the_id(fake: FakeLambda, client: LambdaClient) -> None:
    instance_id = _active(fake, client)

    assert client.destroy_instance(instance_id) is True

    (terminate,) = _calls(fake, "POST", "/api/v1/instance-operations/terminate")
    assert terminate[2] == {"instance_ids": [instance_id]}


def test_every_call_sends_the_key_as_bearer(fake: FakeLambda, client: LambdaClient) -> None:
    fake.revoke_key()

    with pytest.raises(LambdaRequestFailedError) as refused:
        client.list_instances()

    assert refused.value.error == "global/invalid-api-key" and refused.value.status_code == 401


def test_the_key_and_user_data_never_reach_a_repr_or_a_log_line(fake: FakeLambda, client: LambdaClient, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    request = _request()
    instance_id = client.create_instance(A10, request)
    client.show_instance(instance_id)
    client.list_instances()
    client.destroy_instance(instance_id)
    fake.throttle()
    with pytest.raises(LambdaRateLimitedError) as limited:
        client.list_instances()

    for text in (repr(client), repr(request), str(request), caplog.text, str(limited.value)):
        assert FAKE_API_KEY not in text and SECRET_ENV not in text


# -- Offers ------------------------------------------------------------------------------------------------------


def test_offers_are_types_in_regions_with_capacity_in_krater_terms(client: LambdaClient) -> None:
    (offer, west) = client.search_offers(OfferQuery(rental_type="ondemand", gpu_names=("A10",)))

    assert (offer.id, west.id) == (A10, "gpu_1x_a10@us-west-1")
    assert (offer.gpu_name, offer.num_gpus, offer.gpu_ram_mb) == ("A10", 1, 24 * 1024)
    assert offer.on_demand_price == Decimal("1.29") and offer.interruptible_price is None
    assert offer.disk_price_gb_month == 0 and offer.fixed_hourly == 0
    assert (offer.transfer_in_microusd_per_gb, offer.transfer_out_microusd_per_gb) == (0, 0)
    assert (offer.cpu_cores, offer.memory_gb, offer.machine_id, offer.location) == (30, 226.0, None, "us-east-1")


def test_an_interruptible_search_finds_nothing(client: LambdaClient) -> None:
    assert client.search_offers(OfferQuery(rental_type="bid")) == []


def test_offers_are_cheapest_first_and_leave_out_arm_types_and_types_without_capacity(client: LambdaClient) -> None:
    offers = client.search_offers(OfferQuery(rental_type="ondemand"))

    prices = [o.on_demand_price for o in offers]
    assert prices == sorted(prices)
    names = {o.gpu_name for o in offers}
    assert names == {"A10", "RTX A6000", "Q RTX 6000", "A100 SXM4", "H100 PCIE"}  # no GH200 (arm64)
    assert client.search_offers(OfferQuery(rental_type="ondemand", num_gpus=2)) == []  # no capacity anywhere
    (v100,) = client.search_offers(OfferQuery(rental_type="ondemand", num_gpus=8))
    assert v100.gpu_name == "Tesla V100" and v100.on_demand_price == Decimal("6.32")


def test_search_filters(client: LambdaClient) -> None:
    def ids(**query) -> list[str]:
        return [o.id for o in client.search_offers(OfferQuery(rental_type="ondemand", **query))]

    assert ids(gpu_names=("A100",)) == ["gpu_1x_a100_sxm4@us-east-1"]  # a family finds its variants
    assert ids(gpu_names=("H100 SXM",)) == []
    assert ids(min_gpu_ram_gb=48) == ["gpu_1x_a6000@us-south-1", "gpu_1x_h100_pcie@us-west-3"]
    assert ids(disk_gb=1000) == ["gpu_1x_a10@us-east-1", "gpu_1x_a10@us-west-1", "gpu_1x_h100_pcie@us-west-3"]
    assert ids(min_cpu_cores=26, min_memory_gb=225) == [
        "gpu_1x_a10@us-east-1",
        "gpu_1x_a10@us-west-1",
        "gpu_1x_h100_pcie@us-west-3",
    ]
    assert ids(max_price_microusd=1_090_000) == ["gpu_1x_rtx6000@us-west-1", "gpu_1x_a6000@us-south-1"]
    assert ids(min_cuda=13.0) == [] and ids(min_cuda=12.0)
    assert ids(machine_id="1") == [] and ids(min_direct_ports=1) == []


def test_configured_regions_limit_offers(fake: FakeLambda) -> None:
    client = fake.client(regions=("us-west-1",))

    assert {o.location for o in client.search_offers(OfferQuery(rental_type="ondemand"))} == {"us-west-1"}


def test_instance_types_are_asked_once_a_minute(fake: FakeLambda, client: LambdaClient) -> None:
    for _ in range(3):
        client.search_offers(OfferQuery(rental_type="ondemand"))
    assert len(_calls(fake, "GET", "/api/v1/instance-types")) == 1

    fake.no_capacity("gpu_1x_a10")
    fake.advance_clock(61)
    offers = client.search_offers(OfferQuery(rental_type="ondemand", gpu_names=("A10",)))

    assert offers == [] and len(_calls(fake, "GET", "/api/v1/instance-types")) == 2


def test_gpu_descriptions_map_to_canonical_names() -> None:
    cases = {
        "A10 (24 GB PCIe)": ("A10", 24 * 1024),
        "A100 (40 GB SXM4)": ("A100 SXM4", 40 * 1024),
        "A100 (80 GB SXM4)": ("A100 SXM4", 80 * 1024),
        "A100 (40 GB PCIe)": ("A100 PCIE", 40 * 1024),
        "A100 (40 GB)": ("A100", 40 * 1024),
        "H100 (80 GB SXM5)": ("H100 SXM", 80 * 1024),
        "H100 (80 GB PCIe)": ("H100 PCIE", 80 * 1024),
        "RTX A6000 (48 GB)": ("RTX A6000", 48 * 1024),
        "A6000 (48 GB)": ("RTX A6000", 48 * 1024),
        "RTX 6000 (24 GB)": ("Q RTX 6000", 24 * 1024),
        "Tesla V100 (16 GB)": ("Tesla V100", 16 * 1024),
        "B200 (180 GB SXM6)": ("B200", 180 * 1024),
    }
    for description, expected in cases.items():
        assert canonical_gpu(description) == expected, description
        assert gpus.canonical(expected[0]) == expected[0]
    assert canonical_gpu("Mystery 9000 (12 GB)") is None
    assert canonical_gpu("not a description") is None


def test_a_type_krater_cant_name_is_left_out_and_logged_once(
    fake: FakeLambda, client: LambdaClient, caplog, monkeypatch
) -> None:
    from krater.lambda_cloud import fake as fake_module

    odd = ("gpu_1x_mystery", "Mystery 9000 (12 GB)", 1, 10, 4, 16, 512, "x86_64", ("us-east-1",))
    monkeypatch.setattr(fake_module, "FAKE_TYPES", (*fake_module.FAKE_TYPES, odd))
    fake.capacity["gpu_1x_mystery"] = {"us-east-1"}
    # alembic's fileConfig (migration tests) turns off loggers that exist when it runs
    monkeypatch.setattr(logging.getLogger("krater.lambda_cloud.client"), "disabled", False)
    caplog.set_level(logging.WARNING)

    client.search_offers(OfferQuery(rental_type="ondemand"))
    client.forget_catalog()
    offers = client.search_offers(OfferQuery(rental_type="ondemand"))

    assert all("mystery" not in o.id for o in offers)
    assert caplog.text.count("gpu_1x_mystery") == 1


# -- Statuses ----------------------------------------------------------------------------------------------------


def test_a_machine_boots_then_runs(fake: FakeLambda, client: LambdaClient) -> None:
    instance_id = client.create_instance(A10, _request())

    shown = client.show_instance(instance_id)
    assert (shown.phase, shown.status, shown.label, shown.instance_type, shown.region) == (
        Phase.PROVISIONING,
        "booting",
        "krater-test-00001-",
        "gpu_1x_a10",
        "us-east-1",
    )
    fake.settle()
    shown = client.show_instance(instance_id)
    assert (shown.phase, shown.stopping, shown.public_ipaddr) == (Phase.RUNNING, False, "198.51.100.7")


def test_unhealthy_is_interrupted_and_preempted_is_gone(fake: FakeLambda, client: LambdaClient) -> None:
    instance_id = _active(fake, client)

    fake.set_status(instance_id, "unhealthy")
    assert client.show_instance(instance_id).phase is Phase.INTERRUPTED

    fake.preempt(instance_id)
    shown = client.show_instance(instance_id)
    (listed,) = client.list_instances()
    assert shown.phase is Phase.GONE and "preempted" in shown.status_msg
    assert (listed.id, listed.phase) == (instance_id, Phase.GONE)


def test_phase_for_every_status() -> None:
    assert phase_for("booting") is Phase.PROVISIONING
    assert phase_for("active") is Phase.RUNNING
    assert phase_for("unhealthy") is Phase.INTERRUPTED
    assert phase_for("preempted") is Phase.GONE
    assert phase_for("rebuilding") is Phase.PROVISIONING
    assert phase_for(None) is Phase.PROVISIONING


def test_a_terminating_machine_is_gone_at_once_and_destroying_it_again_is_false(
    fake: FakeLambda, client: LambdaClient
) -> None:
    instance_id = _active(fake, client)

    assert client.destroy_instance(instance_id) is True
    assert fake.instances[instance_id].status == "terminating"
    assert client.show_instance(instance_id) is None
    assert client.list_instances() == []
    assert client.destroy_instance(instance_id) is False
    assert len(_calls(fake, "POST", "/api/v1/instance-operations/terminate")) == 1

    fake.settle()
    assert client.show_instance(instance_id) is None and client.destroy_instance(instance_id) is False


def test_list_keeps_only_the_prefix_and_reads_the_label_tag(fake: FakeLambda, client: LambdaClient) -> None:
    _active(fake, client, "krater-test-00001-")
    _active(fake, client, "krater-other-00002-")
    renamed = _active(fake, client, "krater-test-00003-")
    fake.instances[renamed].name = "someone renamed it"

    listed = {i.label for i in client.list_instances(label_prefix="krater-test-")}

    assert listed == {"krater-test-00001-", "krater-test-00003-"}


# -- Errors ------------------------------------------------------------------------------------------------------


def test_no_capacity_and_over_quota_are_unavailable(fake: FakeLambda, client: LambdaClient) -> None:
    fake.no_capacity("gpu_1x_a10", "us-east-1")
    with pytest.raises(LambdaRequestFailedError) as no_room:
        client.create_instance(A10, _request())
    assert no_room.value.error == "instance-operations/launch/insufficient-capacity"
    assert no_room.value.unavailable and not no_room.value.may_have_happened

    fake.over_quota()
    with pytest.raises(LambdaRequestFailedError) as over:
        client.create_instance("gpu_1x_a10@us-west-1", _request())
    assert over.value.error == "global/quota-exceeded" and over.value.unavailable
    assert fake.instances == {}


def test_a_429_is_rate_limited_with_retry_after(fake: FakeLambda, client: LambdaClient) -> None:
    fake.throttle(retry_after=5)

    with pytest.raises(LambdaRateLimitedError) as limited:
        client.list_instances()

    assert limited.value.retry_after == 5 and client.list_instances() == []


def test_launches_wait_out_lambdas_twelve_second_gap(fake: FakeLambda) -> None:
    fake.launch_limit = True
    client = fake.client()
    start = fake.now
    client.create_instance(A10, _request("krater-test-00001-"))
    fake.advance_clock(5)

    client.create_instance(A10, _request("krater-test-00002-"))

    assert fake.now == start + 12 and len(fake.instances) == 2
    fake.advance_clock(30)
    client.create_instance(A10, _request("krater-test-00003-"))
    assert fake.now == start + 42  # no wait once the gap has passed


def test_a_rate_limited_launch_is_a_refusal_not_a_lost_answer(fake: FakeLambda, client: LambdaClient) -> None:
    fake.throttle()

    with pytest.raises(LambdaRequestFailedError) as refused:
        client.create_instance(A10, _request())

    assert refused.value.error == "global/rate-limited" and refused.value.status_code == 429
    assert not refused.value.may_have_happened and not refused.value.unavailable
    assert fake.instances == {}


def test_stop_start_and_bids_are_refused_without_asking_lambda(fake: FakeLambda, client: LambdaClient) -> None:
    instance_id = _active(fake, client)
    fake.requests.clear()

    for call in (
        lambda: client.stop_instance(instance_id),
        lambda: client.start_instance(instance_id),
        lambda: client.change_bid(instance_id, Decimal("1")),
    ):
        with pytest.raises(LambdaRequestFailedError):
            call()
    now = datetime.now(UTC)
    assert client.charges(now, now) == [] and client.account_credit() is None and client.list_ssh_keys() == []
    assert fake.requests == []


def test_a_missing_or_malformed_id_is_none(fake: FakeLambda, client: LambdaClient) -> None:
    assert client.show_instance("0" * 32) is None
    assert client.show_instance("../account") is None
    assert client.destroy_instance("0" * 32) is False


def test_a_lost_launch_answer_is_unavailable(fake: FakeLambda, monkeypatch) -> None:
    import httpx

    def handle(request: httpx.Request) -> httpx.Response:
        response = fake.handle(request)
        if request.url.path.endswith("/launch"):
            return httpx.Response(200, json={"data": {"instance_ids": []}})
        return response

    client = fake.client(transport=httpx.MockTransport(handle))

    with pytest.raises(LambdaUnavailableError):
        client.create_instance(A10, _request())
    assert [i.label for i in client.list_instances()] == ["krater-test-00001-"]


# -- Settings ----------------------------------------------------------------------------------------------------


def test_live_mode_needs_a_key_file_and_an_ssh_key_name(tmp_path) -> None:
    path = tmp_path / "lambda_api_key"
    path.write_text("secret_live-key\n", encoding="utf-8")

    client = build_lambda_client(
        Settings(lambda_mode="live", lambda_api_key_file=str(path), lambda_ssh_key_name="krater", lambda_regions="a,b")
    )

    assert client is not None and client._regions == ("a", "b") and client._api_key == "secret_live-key"
    assert build_lambda_client(Settings(lambda_mode="live", lambda_api_key_file=str(path))) is None
    assert build_lambda_client(Settings(lambda_mode="live", lambda_ssh_key_name="krater")) is None


def test_the_key_may_come_from_the_environment_and_the_file_wins(tmp_path) -> None:
    client = build_lambda_client(Settings(lambda_mode="live", lambda_api_key=" env-key\n", lambda_ssh_key_name="k"))
    assert client is not None and client._api_key == "env-key"

    path = tmp_path / "lambda_api_key"
    path.write_text("file-key\n", encoding="utf-8")
    client = build_lambda_client(
        Settings(lambda_mode="live", lambda_api_key_file=str(path), lambda_api_key="env-key", lambda_ssh_key_name="k")
    )
    assert client is not None and client._api_key == "file-key"


def test_the_fake_is_never_built_in_production() -> None:
    settings = Settings(lambda_mode="fake")
    object.__setattr__(settings, "env", "production")
    assert build_lambda_client(settings) is None


def test_production_refuses_a_fake_lambda() -> None:
    with pytest.raises(ValueError, match="KRATER_LAMBDA_MODE must be 'live'"):
        Settings(
            env="production",
            compute_providers="lambda",
            lambda_mode="fake",
            weave_mode="live",
            pricing_mode="live",
            slack_mode="live",
            s3_mode="live",
        )


def test_lambda_is_registered_on_demand_only_and_paid_from_credits() -> None:
    from krater import providers

    info = providers.info("lambda")
    assert info is not None and info.title == "Lambda" and info.funding == "credits"
    can = info.capabilities
    assert can.on_demand and not (can.interruptible or can.bids or can.boxes or can.self_stop or can.charges)
    assert info.self_stop_method is None and not info.machine_is_host and info.cpu_only
    assert "Q RTX 6000" in info.gpu_names and "GH200" not in info.gpu_names


def test_cpu_only_searches_find_cpu_types(client: LambdaClient) -> None:
    (cpu,) = client.search_offers(OfferQuery(rental_type="ondemand", num_gpus=0, min_cpu_cores=4))

    assert (cpu.id, cpu.gpu_name, cpu.num_gpus, cpu.gpu_ram_mb) == ("cpu_4x_general@us-east-1", gpus.CPU, 0, None)
    assert cpu.on_demand_price == Decimal("0.20")
    assert client.search_offers(OfferQuery(rental_type="ondemand", num_gpus=0, min_cpu_cores=8)) == []
    assert client.search_offers(OfferQuery(rental_type="ondemand", num_gpus=0, gpu_names=("A10",))) == []


def test_a_pull_login_in_lambdas_words_is_hidden() -> None:
    said = "bad user_data: docker login -p kpull_s3cr-et_1"

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": said, "message": said}})

    client = LambdaClient("k", ssh_key_name="k", http_client=httpx.Client(transport=httpx.MockTransport(refuse)))
    with pytest.raises(LambdaRequestFailedError) as refused:
        client.list_instances()
    assert "s3cr-et" not in str(refused.value) and "s3cr-et" not in refused.value.error


def test_a_key_file_that_cannot_be_read_for_a_moment_keeps_the_client(tmp_path, monkeypatch) -> None:
    key = tmp_path / "key"
    key.write_text("k1", encoding="utf-8")
    settings = Settings(lambda_mode="live", lambda_api_key_file=str(key), lambda_ssh_key_name="krater")
    monkeypatch.setattr(lambda_cloud, "get_settings", lambda: settings)
    monkeypatch.setattr(lambda_cloud, "_cached", None)
    first = lambda_cloud.get_lambda_client()
    assert first is not None

    key.unlink()
    assert lambda_cloud.get_lambda_client() is first

    key.write_text("k2", encoding="utf-8")
    rotated = lambda_cloud.get_lambda_client()
    assert rotated is not None and rotated is not first
