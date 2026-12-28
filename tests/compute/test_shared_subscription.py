"""Two Kraters, and their builds, in one Azure subscription (docs/compute/azure.md "One subscription").

Staging's and production's machines sit side by side in one `FakeAzure`, and each Krater lists, sweeps and destroys
only its own: also when one's label prefix is the start of the other's (`krater.providers.labels`). Then what keeps a
build closed off in the jobs' subscription, and the setting that allows it."""

from __future__ import annotations

import base64
import json
import secrets
import uuid
from typing import Any

import pytest

from krater import providers
from krater.azure import builder as azure_builder
from krater.azure.builder import AzureBuildMachines
from krater.azure.errors import AzureRequestFailedError
from krater.azure.fake import FAKE_CREDENTIALS, FakeAzure
from krater.azure.types import CreateVm
from krater.compute import auto_build, build_machine, scheduler
from krater.config import Settings, get_settings
from krater.lambda_cloud import FakeLambda
from krater.lambda_cloud.types import LaunchRequest
from krater.providers.builds import BuildOffer
from krater.providers.labels import owns
from krater.storage.fake import FakeObjectStore
from krater.vast import CreateInstance, FakeVast
from tests.compute.conftest import current_weave
from tests.compute.test_definition_build import _room
from tests.compute.test_scheduler import NOW, RUNNER_SHA, SETTINGS

D4 = "Standard_D4als_v6@eastus2"
SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeAzureKeyNobodyListensFor krater"
#: Prefixes that the settings accept, one the start of the other, as `krater-` is of `krater-prod-`.
SHORT, LONG = "krater-a-", "krater-a-b-"


def _job_label(prefix: str, attempt: int = 1) -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}-{attempt}"


def _build_label(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}-{secrets.token_hex(4)}"


def _vm(fake: FakeAzure, label: str) -> str:
    custom = base64.b64encode(b"#cloud-config\n").decode()
    group = fake.client().create_instance(
        D4, CreateVm(label=label, disk_gb=32, custom_data=custom, ssh_public_key=SSH_KEY)
    )
    fake.settle()
    return group


# -- Which labels are whose -------------------------------------------------------------------------------------


def test_a_label_is_only_the_kraters_whose_prefix_leaves_exactly_an_id_and_an_attempt() -> None:
    job = "0123456789ab"
    assert owns(f"krater-{job}-1", "krater-")
    assert owns(f"krater-prod-{job}-12", "krater-prod-")
    assert not owns(f"krater-prod-{job}-1", "krater-")  # production's, though it starts with staging's prefix
    assert not owns(f"krater-{job}-1", "krater-prod-")
    assert owns(f"build-krater-{job}-deadbeef", "build-krater-")
    assert not owns(f"build-krater-prod-{job}-deadbeef", "build-krater-")
    assert not owns(f"build-krater-{job}-deadbeef", "krater-")  # a build is never a job
    for other in (
        None,
        "",
        "krater-",
        f"krater-{job}",
        f"krater-{job}-",
        f"krater-{job}-1-2",
        f"krater-{job.upper()}-1",
    ):
        assert not owns(other, "krater-"), other


@pytest.mark.parametrize("pair", [("krater-", "krater-prod-"), (SHORT, LONG)])
def test_each_kraters_build_machines_are_only_its_own(pair: tuple[str, str]) -> None:
    staging, production = pair
    fake = FakeAzure()  # one subscription, one service principal
    groups = {
        prefix: _vm(fake, _build_label(prefix) if prefix.startswith("build-") else _job_label(prefix))
        for prefix in (staging, production, f"build-{staging}", f"build-{production}")
    }
    for prefix in (f"build-{staging}", f"build-{production}"):
        machines = AzureBuildMachines(fake.client(), prefix=prefix)
        assert [i.id for i in machines.machines()] == [groups[prefix]], prefix


# -- The jobs' scheduler ------------------------------------------------------------------------------------------


@pytest.fixture
def on_azure(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["azure"])


def _schedule(db_session, fake: FakeAzure, prefix: str) -> scheduler.PassResult:
    settings = SETTINGS.model_copy(
        update={"compute_mode": "off", "compute_providers": ["azure"], "compute_label_prefix": prefix}
    )
    return scheduler.run_all(
        db_session,
        settings,
        now=NOW,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"azure": fake.client()},
    )


@pytest.mark.parametrize(("mine", "theirs"), [(SHORT, LONG), (LONG, SHORT)])
def test_each_kraters_scheduler_sweeps_only_its_own_groups(db_session, on_azure, mine: str, theirs: str) -> None:
    fake = FakeAzure()
    stray = _vm(fake, _job_label(mine))  # one of this Krater's labels that it has no record of
    other = _vm(fake, _job_label(theirs))
    other_build = _vm(fake, _build_label(f"build-{theirs}"))
    own_build = _vm(fake, _build_label(f"build-{mine}"))

    result = _schedule(db_session, fake, mine)
    fake.settle()

    assert result.swept == [stray]
    assert sorted(fake.groups) == sorted([other, other_build, own_build])


def _rent_on(client, provider: str, label: str) -> str:
    if provider == "vast":
        return client.create_instance(len(label), CreateInstance(image="x", disk_gb=8, label=label))
    return client.create_instance("gpu_1x_a10@us-east-1", LaunchRequest(label=label, user_data="#cloud-config\n"))


@pytest.mark.parametrize("provider", ["vast", "lambda"])
@pytest.mark.parametrize(("mine", "theirs"), [(SHORT, LONG), (LONG, SHORT)])
def test_on_vast_and_lambda_too_each_kraters_scheduler_sweeps_only_its_own(
    db_session, monkeypatch, provider: str, mine: str, theirs: str
) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", [provider])
    if provider == "vast":
        fake = FakeVast()
        for offer in (len(_job_label(mine)), len(_job_label(theirs))):
            fake.add_offer(offer, offer, "RTX 3060", dph_base=0.1, min_bid=0.05, storage_cost=0.1, gpu_ram_mb=12288)
    else:
        fake = FakeLambda()
    client = fake.client()
    stray = _rent_on(client, provider, _job_label(mine))
    other = _rent_on(client, provider, _job_label(theirs))
    settings = SETTINGS.model_copy(
        update={"compute_mode": "off", "compute_providers": [provider], "compute_label_prefix": mine}
    )

    result = scheduler.run_all(
        db_session,
        settings,
        now=NOW,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={provider: client},
    )

    assert result.swept == [stray]
    assert [i.id for i in client.list_instances()] == [other]


# -- The builds' sweep --------------------------------------------------------------------------------------------


@pytest.fixture
def builds_on(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "compute_mode", "off")
    monkeypatch.setattr(settings, "compute_providers", ["vast"])
    monkeypatch.setattr(settings, "compute_definition_files", True)
    monkeypatch.setattr(settings, "compute_definition_builder", "azure")


def _sweep_builds(db_session, machines: AzureBuildMachines) -> auto_build.Result:
    store = FakeObjectStore()
    return auto_build.run(
        db_session,
        get_settings().model_copy(update={"base_url": "https://krater.example"}),
        machines,
        weave_client=current_weave[0],
        store=store,
        files=store,
        room=_room(store),
        clock=lambda: NOW,
    )


@pytest.mark.parametrize(("mine", "theirs"), [(SHORT, LONG), (LONG, SHORT)])
def test_each_kraters_build_sweep_deletes_only_its_own_build_machines(
    db_session, builds_on, mine: str, theirs: str
) -> None:
    fake = FakeAzure()
    stray = _vm(fake, _build_label(f"build-{mine}"))
    other = _vm(fake, _build_label(f"build-{theirs}"))
    jobs = [_vm(fake, _job_label(mine)), _vm(fake, _job_label(theirs))]

    result = _sweep_builds(db_session, AzureBuildMachines(fake.client(), prefix=f"build-{mine}"))
    fake.settle()

    assert result.destroyed == [stray]
    assert sorted(fake.groups) == sorted([other, *jobs])


def test_build_machines_destroy_and_create_only_their_own_labels() -> None:
    fake = FakeAzure()
    job = _vm(fake, _job_label("krater-"))
    production = _vm(fake, _build_label("build-krater-prod-"))
    machines = AzureBuildMachines(fake.client(), prefix="build-krater-")
    for ref in (job, production):
        with pytest.raises(AzureRequestFailedError, match="isn't one of this Krater's"):
            machines.destroy(ref)
    offer = BuildOffer(id=D4, interruptible=False, hourly_microusd=1, transfer_microusd_per_gb=1)
    with pytest.raises(AssertionError):
        machines.create(offer, _build_label("build-krater-prod-"), "#!/bin/sh\n")
    fake.settle()
    assert sorted(fake.groups) == sorted([job, production])


# -- A build in the jobs' subscription stays closed off --------------------------------------------------------


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def _a_build(fake: FakeAzure) -> tuple[str, dict[str, Any]]:
    machines = AzureBuildMachines(fake.client(), prefix="build-krater-")
    ref = _build_label("build-krater-")
    script = build_machine.__doc__ or "#!/bin/sh\n"
    machines.create(BuildOffer(id=D4, interruptible=True, hourly_microusd=1, transfer_microusd_per_gb=1), ref, script)
    deployment = next(
        body
        for method, path, _, body in fake.requests
        if method == "PUT" and path.lower().endswith("/deployments/krater")
    )
    fake.settle()
    return ref, deployment


def test_a_build_machine_has_its_own_group_and_network_and_no_identity() -> None:
    fake = FakeAzure()
    job = _vm(fake, _job_label("krater-"))
    ref, deployment = _a_build(fake)
    resources = deployment["properties"]["template"]["resources"]

    # Its own resource group, apart from the job's, and everything it has is in it.
    assert ref in fake.groups and job in fake.groups and ref != job
    assert all("/" not in r["name"] for r in resources)
    kinds = sorted(r["type"] for r in resources)
    assert kinds == sorted(
        [
            "Microsoft.Compute/virtualMachines",
            "Microsoft.Network/networkInterfaces",
            "Microsoft.Network/networkSecurityGroups",
            "Microsoft.Network/publicIPAddresses",
            "Microsoft.Network/virtualNetworks",
        ]
    )
    # A network of its own, joined to nothing: no peering, no other subnet, no reference outside the group.
    (net,) = [r for r in resources if r["type"] == "Microsoft.Network/virtualNetworks"]
    assert "virtualNetworkPeerings" not in _keys(net)
    assert [s["name"] for s in net["properties"]["subnets"]] == ["default"]
    assert "/subscriptions/" not in json.dumps(deployment).lower()
    # Nothing may connect to it.
    (nsg,) = [r for r in resources if r["type"] == "Microsoft.Network/networkSecurityGroups"]
    assert nsg["properties"]["securityRules"] == []
    # No identity in Azure, so it can get no token for the subscription, anywhere in the template.
    assert not {"identity", "userAssignedIdentities", "roleAssignments"} & _keys(deployment)


def test_a_build_machine_gets_no_credential() -> None:
    fake = FakeAzure()
    ref, deployment = _a_build(fake)
    sent = json.dumps(deployment) + base64.b64decode(fake.vm(ref).custom_data).decode()
    for secret in (FAKE_CREDENTIALS.client_secret, FAKE_CREDENTIALS.client_id, FAKE_CREDENTIALS.tenant_id):
        assert secret not in sent
    assert FAKE_CREDENTIALS.subscription_id not in sent


def test_a_builds_firewall_refuses_azures_addresses_and_the_script_checks_both(monkeypatch) -> None:
    assert "169.254.0.0/16" in build_machine.RULES and "168.63.129.16/32" in build_machine.RULES
    monkeypatch.setattr(build_machine, "listed_rules", lambda: "rules")
    tried: list[tuple[str, int]] = []

    def refused(address, timeout):
        tried.append(address)
        raise OSError("refused")

    monkeypatch.setattr(build_machine.socket, "create_connection", refused)
    build_machine.check_network("rules")
    assert tried == [("169.254.169.254", 80), ("168.63.129.16", 80)]

    class Open:
        def close(self) -> None:
            pass

    def platform_open(address, timeout):
        if address[0] == "168.63.129.16":
            return Open()
        raise OSError("refused")

    monkeypatch.setattr(build_machine.socket, "create_connection", platform_open)
    with pytest.raises(build_machine.Stop) as stopped:
        build_machine.check_network("rules")
    assert stopped.value.code == "metadata"


# -- The setting --------------------------------------------------------------------------------------------------

KEYS = '{"tenant_id": "t", "client_id": "c", "client_secret": "s", "subscription_id": "%s"}'


def _live(tmp_path, **changes) -> Settings:
    jobs = tmp_path / "jobs.json"
    jobs.write_text(KEYS % "sub-1")
    values = dict(
        azure_mode="live",
        azure_credentials_file=str(jobs),
        compute_definition_builder="azure",
        compute_label_prefix="krater-prod-",
        azure_regions="eastus2",
    )
    return Settings(**(values | changes))


@pytest.fixture(autouse=True)
def _no_cached_builders(monkeypatch) -> None:
    monkeypatch.setattr(azure_builder, "_cached", None)


def test_sharing_the_jobs_subscription_is_off_by_default(tmp_path) -> None:
    assert Settings().azure_builds_share_jobs_subscription is False
    same = tmp_path / "same.json"
    same.write_text(KEYS % "SUB-1")
    assert providers.build_machines(_live(tmp_path, azure_build_credentials_file=str(same))) is None
    assert providers.build_machines(_live(tmp_path)) is None  # and no build file is no builds


def test_with_the_setting_builds_use_the_jobs_credentials_or_a_file_for_the_same_subscription(tmp_path) -> None:
    shared = providers.build_machines(_live(tmp_path, azure_builds_share_jobs_subscription=True))
    assert shared is not None and shared.prefix == "build-krater-prod-" and "sub-1" in repr(shared)

    same = tmp_path / "same.json"
    same.write_text(KEYS % "SUB-1")
    settings = _live(tmp_path, azure_builds_share_jobs_subscription=True, azure_build_credentials_file=str(same))
    assert "SUB-1" in repr(providers.build_machines(settings))


def test_a_named_build_file_that_cant_be_read_is_never_the_jobs_one(tmp_path) -> None:
    missing = str(tmp_path / "missing.json")
    settings = _live(tmp_path, azure_builds_share_jobs_subscription=True, azure_build_credentials_file=missing)
    assert providers.build_machines(settings) is None


def test_a_job_prefix_may_not_look_like_a_builds() -> None:
    with pytest.raises(ValueError, match="build-"):
        Settings(compute_label_prefix="build-krater-")
