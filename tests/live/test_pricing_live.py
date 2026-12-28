"""Fetches SkyPilot's real, public Vast GPU catalog CSV (see `docs/dev/pricing.md`) and checks it
parses into sane `GpuOffer`/`GpuPrice` data. Marked `@pytest.mark.live` (deselected by default; see
`pyproject.toml`'s `markers`) -- unlike the other `tests/live/` checks, this needs no running server or
credentials, just network access to GitHub, so it skips when nothing answers rather than
requiring specific env vars to opt in. An error status (the file moved) or a file that doesn't parse fails.

Run directly with: `uv run pytest -m live tests/live/test_pricing_live.py -v`
"""

from __future__ import annotations

import httpx
import pytest

from krater.config import Settings
from krater.pricing.catalog import CatalogError, GpuOffer, LiveCatalog
from krater.services.pricing import aggregate_offers

pytestmark = pytest.mark.live


def _real_offers() -> list[GpuOffer]:
    # Only `pricing_catalog_url` matters for `list_gpu_prices` -- no API URL/service token needed
    # (docs/dev/pricing.md: this never talks to a SkyPilot API server).
    settings = Settings()
    client = LiveCatalog(settings.pricing_catalog_url, timeout_seconds=settings.pricing_catalog_fetch_timeout_seconds)
    try:
        return client.list_gpu_prices()
    except CatalogError as exc:
        if isinstance(exc.__cause__, httpx.HTTPError):  # no answer at all; an error status or a parse failure fails
            pytest.skip(f"could not reach SkyPilot's public Vast catalog: {exc}")
        raise


def test_real_vast_catalog_fetches_and_parses() -> None:
    offers = _real_offers()

    assert offers, "expected at least one GPU offer from the real catalog"
    assert all(offer.price_dollars > 0 or offer.price_dollars == 0 for offer in offers)
    names = {offer.accelerator_name for offer in offers}
    # These have been in SkyPilot's Vast catalog since well before this was written; a real regression
    # (e.g. the schema version bumping and this URL 404ing) fails in `_real_offers`, and
    # changed columns leave `offers` empty, asserted above -- this only checks the shape looks like GPU
    # names, not any specific one forever.
    assert any(name.isupper() or any(ch.isdigit() for ch in name) for name in names)


def test_real_vast_catalog_aggregates_without_crashing() -> None:
    offers = _real_offers()

    aggregates = aggregate_offers(offers)

    assert aggregates
    for aggregate in aggregates:
        assert aggregate.on_demand_min_cents > 0
        assert aggregate.on_demand_median_cents >= aggregate.on_demand_min_cents
        assert aggregate.offer_count >= 1
