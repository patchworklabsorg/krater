"""Where Krater's Azure client comes from: the credentials file, the settings, and never a fake in production."""

from __future__ import annotations

import json

import pytest

from krater import providers
from krater.azure import get_azure_client, read_credentials
from krater.azure.types import Credentials
from krater.config import Settings

KEYS = {"tenant_id": "t", "client_id": "c", "client_secret": "secret-5150", "subscription_id": "sub"}


def _file(tmp_path, data: object) -> str:
    path = tmp_path / "azure.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_credentials_parse_and_refuse_a_missing_key() -> None:
    assert Credentials.from_json(json.dumps(KEYS)).subscription_id == "sub"
    assert "secret-5150" not in repr(Credentials.from_json(json.dumps(KEYS)))
    with pytest.raises(ValueError, match="client_secret"):
        Credentials.from_json(json.dumps({k: v for k, v in KEYS.items() if k != "client_secret"}))


def test_a_credentials_file_krater_cant_use_is_none_and_quotes_no_value(tmp_path, caplog) -> None:
    assert read_credentials("") is None and read_credentials(str(tmp_path / "missing.json")) is None
    assert read_credentials(_file(tmp_path, {"client_secret": "secret-5150"})) is None
    assert "tenant_id" in caplog.text and "secret-5150" not in caplog.text


def test_live_mode_reads_the_credentials_file_and_keeps_the_client(tmp_path) -> None:
    path = _file(tmp_path, KEYS)
    settings = Settings(
        azure_mode="live",
        azure_credentials_file=path,
        azure_resource_group="rg-ganymede-sandbox",
        azure_regions="eastus2, westus3",
    )

    client = get_azure_client(settings)

    assert client is not None and client is get_azure_client(settings)
    assert "eastus2" in repr(client) and "westus3" in repr(client) and client.resource_group == "rg-ganymede-sandbox"
    _file(tmp_path, KEYS | {"client_secret": "another"})  # rotated
    assert get_azure_client(settings) is not client
    moved = get_azure_client(settings.model_copy(update={"azure_resource_group": "rg-ganymede-prod"}))
    assert moved.resource_group == "rg-ganymede-prod"
    assert get_azure_client(Settings(azure_mode="live")) is None


def test_live_mode_without_a_resource_group_has_no_azure(tmp_path, caplog) -> None:
    settings = Settings(azure_mode="live", azure_credentials_file=_file(tmp_path, KEYS))

    assert get_azure_client(settings) is None
    assert "KRATER_AZURE_RESOURCE_GROUP" in caplog.text


@pytest.mark.parametrize("region", ["East US 2", "eastus2' or 1 eq 1", ""])
def test_a_region_is_azures_short_name(region: str) -> None:
    with pytest.raises(ValueError):
        Settings(azure_regions=region)


def test_the_fake_is_never_built_in_production() -> None:
    settings = Settings(azure_mode="fake")
    object.__setattr__(settings, "env", "production")
    assert get_azure_client(settings) is None


def test_production_refuses_a_fake_azure() -> None:
    with pytest.raises(ValueError, match="KRATER_AZURE_MODE must be 'live'"):
        Settings(
            env="production",
            compute_providers="azure",
            azure_mode="fake",
            weave_mode="live",
            pricing_mode="live",
            slack_mode="live",
            s3_mode="live",
        )


def test_production_builds_only_under_a_label_prefix_of_its_own() -> None:
    """Without jobs too: another Krater with the same prefix would delete the build machines."""
    with pytest.raises(ValueError, match="KRATER_COMPUTE_LABEL_PREFIX"):
        Settings(
            env="production",
            compute_mode="off",
            compute_definition_builder="azure",
            azure_mode="live",
            weave_mode="live",
            pricing_mode="live",
            slack_mode="live",
            s3_mode="live",
        )


def test_azure_is_registered_for_cpu_only_jobs_and_off_by_default() -> None:
    info = providers.registered()["azure"]

    assert info.cpu_only and info.gpu_names == frozenset() and not info.machine_is_host
    assert "azure" not in Settings().compute_provider_names
    assert "azure" in Settings(compute_providers="vast,azure").compute_provider_names
