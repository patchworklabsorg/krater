"""The GPU catalog (`krater.providers.gpus`): one canonical name per model, and jobs refused a GPU their provider
lacks."""

from __future__ import annotations

import csv
import dataclasses
from pathlib import Path

import pytest

from krater import providers
from krater.config import Settings, get_settings
from krater.providers import gpus
from krater.services.errors import ValidationFailed
from krater.vast import Offer
from krater.vast.fake import _offer
from tests.compute.test_scheduler import _submit

PRICING_CSV = Path(__file__).resolve().parents[1] / "fixtures" / "pricing" / "vast_vms_sample.csv"


@pytest.mark.parametrize("name", Settings().price_history_gpus)
def test_every_tracked_gpu_is_canonical(name: str) -> None:
    assert gpus.canonical(name) == name


def test_every_name_in_the_pricing_catalog_resolves() -> None:
    with PRICING_CSV.open(encoding="utf-8") as f:
        names = {row["AcceleratorName"] for row in csv.DictReader(f)}
    assert names
    assert {name: gpus.canonical(name) for name in names if gpus.canonical(name) is None} == {}


@pytest.mark.parametrize(
    ("alias", "name"),
    [
        ("RTX4090", "RTX 4090"),
        ("rtx 4090", "RTX 4090"),
        ("NVIDIA GeForce RTX 4090", "RTX 4090"),
        ("RTX6000-Ada", "RTX 6000Ada"),
        ("RTXPRO6000WS", "RTX PRO 6000 WS"),
        ("RTXA6000", "RTX A6000"),
        ("V100", "Tesla V100"),
        ("T4", "Tesla T4"),
        ("A100", "A100"),
    ],
)
def test_aliases_resolve(alias: str, name: str) -> None:
    assert gpus.canonical(alias) == name


@pytest.mark.parametrize("name", ["", "GTX 9999", "RTX"])
def test_an_unknown_name_is_none(name: str) -> None:
    assert gpus.canonical(name) is None
    assert gpus.model(name) is None


def test_names_are_unique_and_families_name_real_models() -> None:
    names = gpus.names()
    assert len(names) == len(set(names))
    for model in gpus.MODELS:
        assert all(gpus.canonical(variant) == variant for variant in model.variants)


def test_vast_offers_keep_their_names() -> None:
    raw = _offer(1, 1, "RTX 4090", dph_base=0.3, min_bid=0.2, storage_cost=0.1, gpu_ram_mb=24564)
    assert Offer.from_json(raw).gpu_name == "RTX 4090"
    assert Offer.from_json({**raw, "gpu_name": "GTX 1080"}).gpu_name == "GTX 1080"


@pytest.fixture
def vast_with_only(monkeypatch):
    """Make the active provider Vast with a fixed list of GPU models."""

    def only(*names: str) -> None:
        monkeypatch.setattr(get_settings(), "compute_mode", "vast")
        vast = providers.registered()["vast"]
        monkeypatch.setitem(providers._REGISTRY, "vast", dataclasses.replace(vast, gpu_names=frozenset(names)))

    return only


def test_submit_refuses_a_gpu_the_provider_lacks(db_session, member, project, vast_with_only) -> None:  # noqa: F811
    vast_with_only("RTX 4090", "RTX 3060")
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, gpu_names=("RTX 4090", "H200"))
    assert refused.value.errors["gpu_names"] == "Vast.ai has no H200."


def test_submit_takes_a_gpu_the_provider_has_by_any_alias(db_session, member, project, vast_with_only) -> None:  # noqa: F811
    vast_with_only("RTX 4090")
    job = _submit(db_session, member, project, gpu_names=("RTX4090",))
    assert job.gpu_names == ["RTX4090"]


def test_vast_takes_any_name(db_session, member, project) -> None:  # noqa: F811
    assert providers.registered()["vast"].gpu_names is None
    _submit(db_session, member, project, gpu_names=("GTX 1080",))
