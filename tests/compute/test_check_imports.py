"""The import worker's own check (`krater.compute.check_imports`)."""

from __future__ import annotations

import pytest

from krater.compute import check_imports
from krater.config import get_settings


@pytest.mark.parametrize("on", [True, False])
def test_the_scanner_is_checked_only_with_scans_on(monkeypatch, capsys, on) -> None:
    for name in ("no_direct_route", "no_default_route", "no_host_on_its_network", "proxy_refuses", "database_answers"):
        monkeypatch.setattr(check_imports, name, lambda *args: None)
    for name in ("bucket_is_private", "stores_a_file", "builds", "scans", "tool_versions"):
        monkeypatch.setattr(check_imports, name, lambda *args: [])
    monkeypatch.setattr(get_settings(), "compute_image_scans", on)
    assert check_imports.main() == 0
    assert ("the scanner gets its database" in capsys.readouterr().out) is on
