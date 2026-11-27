"""The provider contract kit (`tests/providers/contract.py`) against every provider Krater has a fake for: Vast (the
real `VastClient` against `FakeVast`) and `FakeCloud`, the in-memory provider of the multi-provider tests."""

from __future__ import annotations

import dataclasses

import httpx
import pytest

from krater import providers
from krater.providers.testing import CLOUD_CAPABILITIES, FakeCloud, cloud_offer, cpu_offer
from krater.vast.client import VastClient
from krater.vast.fake import API_HOST, FakeVast
from tests.providers.contract import *  # noqa: F403
from tests.providers.contract import Harness


def _vast() -> Harness:
    fake = FakeVast()
    state = {"lose_create": False, "time_out": False}

    def handle(request: httpx.Request) -> httpx.Response:
        if state["time_out"]:
            raise httpx.ReadTimeout("timed out", request=request)
        response = fake.handle(request)
        if state["lose_create"] and request.method == "PUT" and "/asks/" in request.url.path:
            state["lose_create"] = False
            raise httpx.ReadTimeout("the answer never came", request=request)  # Vast made it anyway
        return response

    transport = httpx.MockTransport(handle)
    client = VastClient(
        fake.api_key,
        base_url=f"https://{API_HOST}",
        http_client=httpx.Client(transport=transport),
        logs_http_client=httpx.Client(transport=transport),
        sleep=lambda _: None,
    )

    def charge(instance_id: str) -> None:
        fake.add_charge(instance_id, gpu="0.05", disk="0.01")

    return Harness(
        info=providers.registered()["vast"],
        client=client,
        missing_id="1",
        lose_next_create=lambda: state.update(lose_create=True),
        time_out=lambda: state.update(time_out=True),
        set_unknown_status=lambda instance_id, status: fake.set_status(instance_id, status, intended_status=status),
        add_charge=charge,
    )


def _cloud() -> Harness:
    fake = FakeCloud(
        offers=[cloud_offer("c-1"), cloud_offer("c-2", "RTX 4090", hourly="0.40", spot=None), cpu_offer("cpu-1")]
    )
    info = providers.ProviderInfo(
        name="contract-cloud",
        title="Fake Cloud",
        # Charges on, so the kit's charges check runs against the fake's charges too.
        capabilities=dataclasses.replace(CLOUD_CAPABILITIES, charges=True),
        self_stop_method=None,
        client=lambda settings: fake,
        create_request=lambda launch: launch,
        machine_is_host=False,
        cpu_only=True,
    )
    return Harness(
        info=info,
        client=fake,
        missing_id="vm-0",
        lose_next_create=lambda: fake.lose_next.add("create_instance"),
        time_out=lambda: fake.failing.update(FakeCloud.CALLS),
        add_charge=lambda instance_id: fake.add_charge(instance_id, "0.05"),
    )


@pytest.fixture(params=["vast", "cloud"])
def harness(request) -> Harness:
    return {"vast": _vast, "cloud": _cloud}[request.param]()
