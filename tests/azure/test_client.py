"""`AzureClient` against `FakeAzure` (docs/compute/azure.md): request shapes, the sign-in token, every phase, the
errors the scheduler branches on, and offers."""

from __future__ import annotations

import base64
import json
import logging
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from krater.azure import skus
from krater.azure.client import AzureClient
from krater.azure.errors import (
    AzureRateLimitedError,
    AzureRequestFailedError,
    AzureUnavailableError,
    no_capacity,
    reason,
)
from krater.azure.fake import FAKE_CREDENTIALS, FakeAzure
from krater.azure.prices import SizePrice, StaticPrices
from krater.azure.types import CreateVm, Credentials, phase_for
from krater.providers import Phase, gpus
from krater.providers.types import OfferQuery

D4 = "Standard_D4als_v6@eastus2"
SECRET_ENV = "runner-token-5e4d3c2b1a"
SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeAzureKeyNobodyListensFor krater"


@pytest.fixture
def fake() -> FakeAzure:
    return FakeAzure()


@pytest.fixture
def client(fake: FakeAzure) -> AzureClient:
    return fake.client()


def _request(label: str = "krater-test-00001-", **changes) -> CreateVm:
    custom = base64.b64encode(f"#cloud-config\nenv: {SECRET_ENV}\n".encode()).decode()
    values = dict(label=label, disk_gb=32, custom_data=custom, ssh_public_key=SSH_KEY, spot=False)
    values.update(changes)
    return CreateVm(**values)


def _arm(fake: FakeAzure, method: str | None = None, contains: str = "") -> list[tuple]:
    return [r for r in fake.requests if (method is None or r[0] == method) and contains.lower() in r[1].lower()]


def _running(fake: FakeAzure, client: AzureClient, label: str = "krater-test-00001-", **changes) -> str:
    instance_id = client.create_instance(D4, _request(label, **changes))
    fake.settle()
    return instance_id


# -- Request shapes ----------------------------------------------------------------------------------------------


def test_create_makes_a_tagged_group_then_one_deployment(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = client.create_instance(D4, _request())

    assert instance_id == "krater-test-00001-"
    (group_put,) = _arm(fake, "PUT", "/resourcegroups/krater-test-00001-")[:1]
    _, path, query, body = group_put
    sub = FAKE_CREDENTIALS.subscription_id
    assert path == f"/subscriptions/{sub}/resourcegroups/krater-test-00001-"
    assert query["api-version"] == "2021-04-01"
    assert body == {
        "location": "eastus2",
        "tags": {
            "krater-label": "krater-test-00001-",
            "krater-size": "Standard_D4als_v6",
            "krater-priority": "on-demand",
        },
    }
    (deployment,) = _arm(fake, "PUT", "/deployments/krater")
    properties = deployment[3]["properties"]
    assert properties["mode"] == "Incremental"
    template = properties["template"]
    assert template["parameters"] == {"customData": {"type": "securestring"}, "sshPublicKey": {"type": "securestring"}}
    kinds = [r["type"] for r in template["resources"]]
    assert kinds == [
        "Microsoft.Network/networkSecurityGroups",
        "Microsoft.Network/virtualNetworks",
        "Microsoft.Network/publicIPAddresses",
        "Microsoft.Network/networkInterfaces",
        "Microsoft.Compute/virtualMachines",
    ]
    assert all(r["tags"] == {"krater-label": "krater-test-00001-"} for r in template["resources"])
    closed = template["resources"][0]
    assert closed["properties"] == {"securityRules": []}  # Azure's own rules let nothing in from the internet
    nic = template["resources"][3]
    assert "'closed'" in nic["properties"]["networkSecurityGroup"]["id"]
    ip = template["resources"][2]
    assert ip["sku"] == {"name": "Standard"} and ip["properties"]["publicIPAllocationMethod"] == "Static"
    vm = template["resources"][4]
    assert vm["name"] == "vm" and vm["location"] == "eastus2"
    assert vm["properties"]["hardwareProfile"] == {"vmSize": "Standard_D4als_v6"}
    assert vm["properties"]["osProfile"]["customData"] == "[parameters('customData')]"
    assert vm["properties"]["osProfile"]["linuxConfiguration"]["disablePasswordAuthentication"] is True
    disk = vm["properties"]["storageProfile"]["osDisk"]
    assert disk["diskSizeGB"] == 32 and disk["deleteOption"] == "Delete"
    assert vm["properties"]["storageProfile"]["imageReference"]["offer"] == "ubuntu-24_04-lts"
    # No plan (nobody has to accept terms) and no identity (the machine can do nothing in Azure).
    assert "priority" not in vm["properties"] and "identity" not in vm and "plan" not in vm


def test_the_custom_data_is_a_parameter_and_never_in_the_template(fake: FakeAzure, client: AzureClient) -> None:
    request = _request()
    client.create_instance(D4, request)

    (deployment,) = _arm(fake, "PUT", "/deployments/krater")
    properties = deployment[3]["properties"]
    assert properties["parameters"]["customData"] == {"value": request.custom_data}
    assert request.custom_data not in json.dumps(properties["template"])
    shown = client._get(client._deployment_path("krater-test-00001-"), api_version="2021-04-01")
    assert request.custom_data not in json.dumps(shown)  # a securestring never comes back


def test_a_spot_create_is_never_evicted_for_its_price(fake: FakeAzure, client: AzureClient) -> None:
    client.create_instance(D4, _request(spot=True))

    (deployment,) = _arm(fake, "PUT", "/deployments/krater")
    vm = deployment[3]["properties"]["template"]["resources"][4]["properties"]
    assert vm["priority"] == "Spot" and vm["evictionPolicy"] == "Delete"
    assert vm["billingProfile"] == {"maxPrice": -1}


@pytest.mark.parametrize(("size", "controller"), [("Standard_D4als_v6", "NVMe"), ("Standard_D8as_v5", "SCSI")])
def test_the_disk_controller_is_the_sizes_own(fake: FakeAzure, client: AzureClient, size: str, controller: str) -> None:
    client.create_instance(f"{size}@eastus2", _request())

    (deployment,) = _arm(fake, "PUT", "/deployments/krater")
    vm = deployment[3]["properties"]["template"]["resources"][4]["properties"]
    assert vm["storageProfile"]["diskControllerType"] == controller


def test_stop_deallocates_and_start_starts(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client)

    client.stop_instance(instance_id)
    fake.settle()
    client.start_instance(instance_id)

    posts = [r[1] for r in _arm(fake, "POST")]
    vm = f"/resourcegroups/{instance_id}/providers/Microsoft.Compute/virtualMachines/vm"
    assert [p.split(vm)[1] for p in posts] == ["/deallocate", "/start"]
    assert all(r[2]["api-version"] == "2024-07-01" for r in _arm(fake, "POST"))


def test_list_sends_one_tag_filter_and_one_vm_listing(fake: FakeAzure, client: AzureClient) -> None:
    _running(fake, client)
    fake.requests.clear()

    client.list_instances(label_prefix="krater-test-")

    (groups, vms) = fake.requests
    assert groups[1].endswith("/resourcegroups") and groups[2]["$filter"] == "tagName eq 'krater-label'"
    assert vms[1].endswith("/providers/Microsoft.Compute/virtualMachines") and vms[2]["statusOnly"] == "true"


def test_a_size_or_region_krater_doesnt_rent_is_refused_before_azure(fake: FakeAzure, client: AzureClient) -> None:
    for offer in ("Standard_NC4as_T4_v3@eastus2", "Standard_D4als_v6@northeurope", "nonsense"):
        with pytest.raises((AzureRequestFailedError, ValueError)):
            client.create_instance(offer, _request())
    assert fake.requests == []


def test_a_label_azure_cant_name_a_group_is_refused(fake: FakeAzure, client: AzureClient) -> None:
    with pytest.raises(ValueError):
        client.create_instance(D4, _request("krater/job."))
    assert fake.requests == []


# -- The sign-in token -------------------------------------------------------------------------------------------


def test_the_token_is_cached_and_fetched_again_near_expiry(fake: FakeAzure, client: AzureClient) -> None:
    client.list_instances()
    client.list_instances()
    assert fake.tokens_issued == 1

    fake.advance_clock(3600 - 301)
    client.list_instances()
    assert fake.tokens_issued == 1

    fake.advance_clock(2)  # within five minutes of expiry
    client.list_instances()
    assert fake.tokens_issued == 2


def test_a_401_signs_in_again_once(fake: FakeAzure, client: AzureClient) -> None:
    client.list_instances()
    fake.expire_tokens()

    assert client.list_instances() == []
    assert fake.tokens_issued == 2


def test_a_refused_sign_in_names_the_code_and_not_the_secret(fake: FakeAzure) -> None:
    wrong = Credentials(
        tenant_id=FAKE_CREDENTIALS.tenant_id,
        client_id=FAKE_CREDENTIALS.client_id,
        client_secret="not-the-secret-77",
        subscription_id=FAKE_CREDENTIALS.subscription_id,
    )
    client = AzureClient(
        wrong,
        regions=("eastus2",),
        prices=StaticPrices({}),
        http_client=httpx.Client(transport=fake.transport()),
        clock=lambda: fake.now,
    )

    with pytest.raises(AzureRequestFailedError) as refused:
        client.list_instances()

    assert refused.value.error == "invalid_client" and "not-the-secret-77" not in str(refused.value)


def test_the_secret_and_token_never_reach_a_repr_or_a_log_line(fake: FakeAzure, client: AzureClient, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    request = _request()
    instance_id = client.create_instance(D4, request)
    fake.settle()
    client.show_instance(instance_id)
    client.destroy_instance(instance_id)

    for text in (repr(FAKE_CREDENTIALS), repr(client), repr(request), str(request), caplog.text):
        assert FAKE_CREDENTIALS.client_secret not in text
        assert "fake-azure-token" not in text
        assert request.custom_data not in text and SECRET_ENV not in text


# -- Phases ------------------------------------------------------------------------------------------------------


def test_a_create_is_provisioning_until_the_vm_runs(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = client.create_instance(D4, _request())
    shown = client.show_instance(instance_id)
    assert (shown.phase, shown.status, shown.deployment_state) == (Phase.PROVISIONING, "running", "Running")

    fake.tick()  # the VM exists and is starting
    assert client.show_instance(instance_id).phase is Phase.PROVISIONING

    fake.tick()
    shown = client.show_instance(instance_id)
    assert (shown.phase, shown.stopping, shown.status) == (Phase.RUNNING, False, "running")
    assert (shown.label, shown.region, shown.size, shown.machine_id) == (
        "krater-test-00001-",
        "eastus2",
        "Standard_D4als_v6",
        None,
    )


def test_deallocating_is_still_running_with_a_stop_under_way_then_stopped(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client)
    client.stop_instance(instance_id)

    shown = client.show_instance(instance_id)
    assert (shown.phase, shown.stopping, shown.status) == (Phase.RUNNING, True, "deallocating")

    fake.settle()
    shown = client.show_instance(instance_id)
    assert (shown.phase, shown.stopping, shown.status) == (Phase.STOPPED, False, "deallocated")

    client.start_instance(instance_id)
    assert client.show_instance(instance_id).phase is Phase.PROVISIONING
    fake.settle()
    assert client.show_instance(instance_id).phase is Phase.RUNNING


def test_a_shutdown_from_inside_is_stopped_but_still_says_so(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client)
    fake.set_power(instance_id, "stopped")  # Azure keeps billing this one

    shown = client.show_instance(instance_id)

    assert (shown.phase, shown.status) == (Phase.STOPPED, "stopped")


def test_an_unknown_power_state_is_provisioning(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client)
    fake.set_power(instance_id, "hibernating")

    assert client.show_instance(instance_id).phase is Phase.PROVISIONING


def test_an_evicted_spot_vm_is_gone_and_its_group_stays_listed(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client, spot=True)
    fake.evict(instance_id)

    shown = client.show_instance(instance_id)
    (listed,) = client.list_instances()

    assert shown.phase is Phase.GONE and shown.status_msg == "Azure took the Spot VM back"
    assert not shown.no_capacity
    assert (listed.id, listed.phase) == (instance_id, Phase.GONE)


def test_a_create_that_fails_halfway_is_gone_with_azures_code(fake: FakeAzure, client: AzureClient) -> None:
    fake.fail_next_deployment("ZonalAllocationFailed")
    instance_id = client.create_instance(D4, _request())
    fake.settle()

    shown = client.show_instance(instance_id)

    assert shown.phase is Phase.GONE and shown.deployment_state == "Failed"
    assert "ZonalAllocationFailed" in shown.status_msg and shown.no_capacity
    assert client.list_instances()[0].phase is Phase.GONE  # the group is left for Krater to delete


def test_a_vm_whose_allocation_failed_is_gone(fake: FakeAzure, client: AzureClient) -> None:
    fake.fail_next_deployment("AllocationFailed", vm="failed")
    instance_id = client.create_instance(D4, _request())
    fake.tick()
    assert client.show_instance(instance_id).phase is Phase.PROVISIONING
    fake.settle()

    shown = client.show_instance(instance_id)

    assert shown.phase is Phase.GONE and shown.provisioning_state == "Failed" and shown.no_capacity


def test_a_create_that_fails_for_another_reason_is_stopped_not_gone(fake: FakeAzure, client: AzureClient) -> None:
    fake.fail_next_deployment("ImageNotFound")
    instance_id = client.create_instance(D4, _request())
    fake.settle()

    shown = client.show_instance(instance_id)

    # GONE would have the scheduler try the same impossible request for ever.
    assert shown.phase is Phase.STOPPED and not shown.no_capacity and "ImageNotFound" in shown.status_msg


def test_a_group_without_a_deployment_is_gone(fake: FakeAzure, client: AzureClient) -> None:
    # The deployment's PUT never reached Azure, so no machine is on its way.
    fake.make_group("krater-test-00009-")

    shown = client.show_instance("krater-test-00009-")

    assert shown.phase is Phase.GONE and not shown.no_capacity and shown.status_msg == "the VM was never made"


QUOTA = "Operation results in exceeding quota limits of Core. Maximum allowed: 4, Current in use: 4."


@pytest.mark.parametrize("as_text", [False, True], ids=["nested", "as JSON text"])
@pytest.mark.parametrize("vm", ["absent", "failed"])
def test_a_quota_found_used_up_after_the_create_is_no_capacity_too(fake, client, vm, as_text) -> None:
    fake.fail_next_deployment("OperationNotAllowed", QUOTA, vm=vm, as_text=as_text)
    instance_id = client.create_instance(D4, _request())
    fake.settle()

    for shown in (client.show_instance(instance_id), client.list_instances()[0]):
        assert shown.phase is Phase.GONE and shown.no_capacity
        assert "OperationNotAllowed" in shown.status_msg and "Maximum allowed: 4" in shown.status_msg


@pytest.mark.parametrize("vm", ["absent", "failed"])
def test_the_same_code_for_another_reason_is_stopped(fake, client, vm) -> None:
    ids = "11111111-2222-3333-4444-555555555555"
    fake.fail_next_deployment("OperationNotAllowed", f"The size isn't allowed in subscription {ids}.", vm=vm)
    instance_id = client.create_instance(D4, _request())
    fake.settle()

    shown = client.show_instance(instance_id)
    assert shown.phase is Phase.STOPPED and not shown.no_capacity
    assert "isn't allowed in subscription ..." in shown.status_msg and ids not in shown.status_msg


def test_the_reason_in_an_error() -> None:
    def nested(*details):
        return {"code": "DeploymentFailed", "message": "See details.", "details": list(details)}

    network, full = {"code": "Conflict", "message": "a"}, {"code": "AllocationFailed", "message": "b"}
    assert reason(nested(network, full)) == ("AllocationFailed", "b")  # wherever it stands
    assert reason(nested(nested(network), {"code": "Other", "message": "c"})) == ("Conflict", "a")
    assert reason({"code": "Conflict", "message": '{"status": "Failed", "error": {"code": "X", "message": "d"}}'}) == (
        "X",
        "d",
    )
    assert reason({"code": "Conflict", "message": "{not json"}) == ("Conflict", "{not json")
    assert reason(nested("text", None, {"message": "no code"})) == ("DeploymentFailed", "See details.")
    for nothing in (None, "text", {}, []):
        assert reason(nothing) == (None, "")


def test_phase_for_every_case() -> None:
    cases = {
        (None, None, None, None): (Phase.GONE, False),
        (None, None, "Running", None): (Phase.PROVISIONING, False),
        (None, None, "Succeeded", None): (Phase.GONE, False),
        (None, None, "Failed", "AllocationFailed"): (Phase.GONE, False),
        (None, None, "Failed", "InvalidParameter"): (Phase.STOPPED, False),
        ("Creating", None, "Running", None): (Phase.PROVISIONING, False),
        ("Failed", None, None, "SkuNotAvailable"): (Phase.GONE, False),
        ("Succeeded", "starting", None, None): (Phase.PROVISIONING, False),
        ("Succeeded", "running", None, None): (Phase.RUNNING, False),
        ("Succeeded", "stopping", None, None): (Phase.RUNNING, True),
        ("Succeeded", "deallocating", None, None): (Phase.RUNNING, True),
        ("Succeeded", "stopped", None, None): (Phase.STOPPED, False),
        ("Succeeded", "deallocated", None, None): (Phase.STOPPED, False),
        ("Succeeded", "warping", None, None): (Phase.PROVISIONING, False),
    }
    for (provisioning, power, deployment, failure), expected in cases.items():
        found = phase_for(
            vm_provisioning=provisioning,
            power=power,
            deployment_state=deployment,
            failed=failure is not None,
            no_capacity=no_capacity(failure, ""),
        )
        assert found == expected, (provisioning, power, deployment, failure)


def test_a_spot_machine_shows_the_spot_price_now(fake: FakeAzure, client: AzureClient) -> None:
    spot = _running(fake, client, "krater-test-00001-", spot=True)
    on_demand = _running(fake, client, "krater-test-00002-")

    assert client.show_instance(spot).current_hourly == Decimal("0.029753")
    assert client.show_instance(on_demand).current_hourly is None


# -- Destroying --------------------------------------------------------------------------------------------------


def test_a_deleting_group_is_gone_at_once_and_destroying_it_again_is_false(
    fake: FakeAzure, client: AzureClient
) -> None:
    instance_id = _running(fake, client)

    assert client.destroy_instance(instance_id) is True
    assert fake.groups[instance_id].state == "Deleting"  # Azure is still at it
    assert client.show_instance(instance_id) is None
    assert client.list_instances() == []
    assert client.destroy_instance(instance_id) is False
    assert len(_arm(fake, "DELETE")) == 1

    fake.settle()
    assert fake.groups == {} and client.destroy_instance(instance_id) is False


def test_a_delete_that_fails_brings_the_group_back_for_the_sweep(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client)
    fake.fail_next_delete()

    client.destroy_instance(instance_id)
    fake.settle()

    (listed,) = client.list_instances(label_prefix="krater-test-")
    assert (listed.id, listed.label) == (instance_id, "krater-test-00001-")
    assert client.destroy_instance(instance_id) is True


def test_a_refused_create_deletes_the_group_it_made(fake: FakeAzure, client: AzureClient) -> None:
    fake.refuse_next_deployment()

    with pytest.raises(AzureRequestFailedError) as refused:
        client.create_instance(D4, _request())

    assert refused.value.error == "QuotaExceeded" and refused.value.status_code == 400
    assert refused.value.unavailable and not refused.value.may_have_happened
    assert "quota" in str(refused.value)
    assert len(_arm(fake, "DELETE", "/resourcegroups/krater-test-00001-")) == 1
    assert client.show_instance("krater-test-00001-") is None


def test_a_create_turned_away_before_the_vm_says_it_made_nothing(fake: FakeAzure, client: AzureClient) -> None:
    client.list_instances()
    fake.throttle()  # the group's PUT

    with pytest.raises(AzureUnavailableError) as failed:
        client.create_instance(D4, _request())

    assert failed.value.not_done and client.list_instances() == []


# -- Errors ------------------------------------------------------------------------------------------------------


def test_a_429_is_rate_limited_with_retry_after(fake: FakeAzure, client: AzureClient) -> None:
    client.list_instances()
    fake.throttle(retry_after=17)

    with pytest.raises(AzureRateLimitedError) as limited:
        client.list_instances()

    assert limited.value.retry_after == 17
    assert client.list_instances() == []


def test_another_operation_under_way_is_unavailable(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client)
    client.stop_instance(instance_id)

    with pytest.raises(AzureUnavailableError) as busy:
        client.start_instance(instance_id)  # the deallocate hasn't finished

    assert not isinstance(busy.value, AzureRequestFailedError)


def test_which_refusals_mean_unavailable() -> None:
    def refused(code: str, message: str = "") -> AzureRequestFailedError:
        return AzureRequestFailedError(message, status_code=409, error=code)

    assert refused("SkuNotAvailable").unavailable
    assert refused("AllocationFailed").unavailable
    assert refused("OperationNotAllowed", "exceeding approved Total Regional Cores quota").unavailable
    assert not refused("OperationNotAllowed", "the VM is marked for deletion").unavailable
    assert not refused("InvalidParameter").unavailable


def test_change_bid_is_refused_azure_has_no_bids(fake: FakeAzure, client: AzureClient) -> None:
    instance_id = _running(fake, client, spot=True)

    with pytest.raises(AzureRequestFailedError) as refused:
        client.change_bid(instance_id, Decimal("0.2"))

    assert refused.value.error == "no_bids"


def test_calls_on_a_missing_machine(fake: FakeAzure, client: AzureClient) -> None:
    assert client.show_instance("krater-nothing-") is None
    assert client.show_instance("not a group name!") is None
    assert client.destroy_instance("krater-nothing-") is False
    with pytest.raises(AzureRequestFailedError) as missing:
        client.stop_instance("krater-nothing-")
    assert missing.value.status_code == 404


def test_lists_follow_next_link(fake: FakeAzure) -> None:
    fake.page_size = 2
    client = fake.client()
    for n in range(5):
        client.create_instance(D4, _request(f"krater-test-{n:05d}-"))
    fake.settle()

    listed = client.list_instances(label_prefix="krater-test-")

    assert sorted(i.id for i in listed) == [f"krater-test-{n:05d}-" for n in range(5)]
    assert all(i.phase is Phase.RUNNING for i in listed)
    assert any("$skiptoken" in r[2] for r in fake.requests)


def test_list_keeps_only_the_prefix_and_reads_deployments_only_for_groups_without_a_vm(
    fake: FakeAzure, client: AzureClient
) -> None:
    _running(fake, client, "krater-test-00001-")
    _running(fake, client, "krater-other-00003-")
    client.create_instance(D4, _request("krater-test-00002-"))  # no VM yet
    fake.requests.clear()

    listed = {i.id: i.phase for i in client.list_instances(label_prefix="krater-test-")}

    assert listed == {"krater-test-00001-": Phase.RUNNING, "krater-test-00002-": Phase.PROVISIONING}
    assert [r[1].rsplit("/", 5)[1] for r in _arm(fake, "GET", "/deployments/")] == ["krater-test-00002-"]


def test_a_vm_id_with_the_group_upper_cased_still_matches(fake: FakeAzure, client: AzureClient) -> None:
    # FakeAzure upper-cases group names in VM ids, as ARM sometimes does.
    _running(fake, client)

    (listed,) = client.list_instances()

    assert listed.phase is Phase.RUNNING


def test_charges_credit_and_keys_answer_without_azure(fake: FakeAzure, client: AzureClient) -> None:
    now = datetime.now(UTC)
    assert client.charges(now, now) == [] and client.account_credit() is None and client.list_ssh_keys() == []
    assert fake.requests == []


# -- Offers ------------------------------------------------------------------------------------------------------


def _prices() -> StaticPrices:
    return StaticPrices(
        {
            ("Standard_D4als_v6", "eastus2"): SizePrice(Decimal("0.161"), Decimal("0.029753")),
            ("Standard_D4as_v6", "eastus2"): SizePrice(Decimal("0.182"), Decimal("0.033634")),
            ("Standard_D8as_v5", "eastus2"): SizePrice(Decimal("0.344"), None),
        }
    )


@pytest.fixture
def priced(fake: FakeAzure) -> AzureClient:
    return fake.client(regions=("eastus2",), prices=_prices())


def _query(rental_type: str = "bid", **changes) -> OfferQuery:
    return OfferQuery(rental_type=rental_type, num_gpus=0, disk_gb=changes.pop("disk_gb", 20), **changes)


def test_offers_are_sizes_in_regions_in_krater_terms(priced: AzureClient) -> None:
    offer = priced.search_offers(_query())[0]

    assert offer.id == offer.machine_id == D4 and offer.location == "eastus2"
    assert (offer.gpu_name, offer.num_gpus, offer.gpu_ram_mb) == (gpus.CPU, 0, None)
    assert (offer.on_demand_price, offer.interruptible_price) == (Decimal("0.161"), Decimal("0.029753"))
    assert offer.fixed_hourly == Decimal("0.005")
    assert (offer.transfer_in_microusd_per_gb, offer.transfer_out_microusd_per_gb) == (0, 87_000)
    assert (offer.cpu_cores, offer.memory_gb) == (4, 8)


@pytest.mark.parametrize(("disk_gb", "monthly"), [(20, "2.40"), (22, "2.40"), (23, "4.80"), (100, "9.60")])
def test_the_disk_costs_what_azure_bills_for_the_whole_size(priced: AzureClient, disk_gb: int, monthly: str) -> None:
    offer = priced.search_offers(_query(disk_gb=disk_gb))[0]

    assert offer.disk_price_gb_month * disk_gb == pytest.approx(Decimal(monthly))


def test_a_spot_search_skips_sizes_without_a_spot_price(priced: AzureClient) -> None:
    assert [o.id for o in priced.search_offers(_query())] == [D4, "Standard_D4as_v6@eastus2"]
    assert "Standard_D8as_v5@eastus2" in [o.id for o in priced.search_offers(_query("ondemand"))]


def test_a_search_finds_the_cheapest_size_with_enough_cores_and_memory(priced: AzureClient) -> None:
    found = priced.search_offers(_query("ondemand", min_cpu_cores=4, min_memory_gb=16))

    assert [o.id for o in found] == ["Standard_D4as_v6@eastus2", "Standard_D8as_v5@eastus2"]


def test_what_azure_cant_meet_finds_nothing(priced: AzureClient) -> None:
    for query in (
        OfferQuery(rental_type="bid"),  # a GPU search
        OfferQuery(rental_type="bid", gpu_names=("Tesla T4",)),
        _query(machine_id="42"),
        _query(min_direct_ports=1),
        _query(min_cpu_cores=16),
        _query(disk_gb=4000),
    ):
        assert priced.search_offers(query) == [], query


def test_a_transfer_cap_under_azures_price_finds_nothing_and_says_so_once(priced: AzureClient, caplog) -> None:
    for _ in range(2):
        assert priced.search_offers(_query(max_transfer_microusd_per_gb=20_000)) == []

    assert caplog.text.count("leaves out every Azure machine") == 1 and "$87.00/TB" in caplog.text
    assert priced.search_offers(_query(max_transfer_microusd_per_gb=87_000))


def test_max_price_keeps_waiting_searches_empty(priced: AzureClient) -> None:
    assert priced.search_offers(_query(max_price_microusd=29_752)) == []
    assert len(priced.search_offers(_query(max_price_microusd=29_753))) == 1


def test_eviction_rates_go_on_spot_offers_and_are_read_once_a_day(fake: FakeAzure) -> None:
    fake.eviction_rates = {("Standard_D4als_v6", "eastus2"): "5-10", ("Standard_D4as_v6", "eastus2"): "20+"}
    client = fake.client(regions=("eastus2",), prices=_prices())

    rates = {o.id: o.interruption_rate for o in client.search_offers(_query())}
    client.search_offers(_query())

    assert rates == {D4: 0.075, "Standard_D4as_v6@eastus2": 0.2}
    (asked,) = _arm(fake, "POST", "ResourceGraph")
    assert asked[3]["subscriptions"] == [FAKE_CREDENTIALS.subscription_id]
    assert "microsoft.compute/skuspotevictionrate/location" in asked[3]["query"]
    fake.advance_clock(24 * 3600 + 1)
    client.search_offers(_query())
    assert len(_arm(fake, "POST", "ResourceGraph")) == 2


def test_a_search_works_without_eviction_rates(fake: FakeAzure) -> None:
    client = fake.client(regions=("eastus2",), prices=_prices())
    fake.throttle()

    found = client.search_offers(_query())

    assert found and all(o.interruption_rate is None for o in found)
    assert all(o.interruption_rate is None for o in client.search_offers(_query("ondemand")))


class _OneRegionDown:
    def price(self, size: str, region: str) -> SizePrice | None:
        if region == "westus2":
            raise AzureUnavailableError("no prices")
        return _prices().price(size, region)


def test_a_region_without_prices_is_left_out_and_none_at_all_is_an_error(fake: FakeAzure) -> None:
    both = fake.client(regions=("westus2", "eastus2"), prices=_OneRegionDown())
    assert {o.location for o in both.search_offers(_query())} == {"eastus2"}

    with pytest.raises(AzureUnavailableError):
        fake.client(regions=("westus2",), prices=_OneRegionDown()).search_offers(_query())


def test_sizes_are_cpu_only_and_found_whatever_the_case() -> None:
    assert len({size.name for size in skus.SIZES}) == len(skus.SIZES) == 24
    found = skus.size("standard_d4als_v6")
    assert (found.name, found.vcpus, found.memory_gb, found.nvme) == ("Standard_D4als_v6", 4, 8, True)
    assert skus.size("Standard_NC4as_T4_v3") is None


def test_a_refusal_names_no_subscription_or_client(fake: FakeAzure, client: AzureClient) -> None:
    """It can reach the job's events, which the team reads."""
    who = "11111111-2222-3333-4444-555555555555"
    fake.refuse_next_deployment("AuthorizationFailed", f"The client '{who}' may not write '/subscriptions/{who}'.")
    with pytest.raises(AzureRequestFailedError) as refused:
        client.create_instance(D4, _request())
    text = str(refused.value)
    assert "AuthorizationFailed" in text and "The client '...' may not write" in text
    assert who not in text and FAKE_CREDENTIALS.subscription_id not in text
