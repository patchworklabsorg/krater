"""Alembic's logging config switches off every logger that exists when the database is migrated, so a test that reads
`caplog` would see nothing, and one that checks for a secret in it would always pass."""

from __future__ import annotations

import logging

import pytest


@pytest.fixture(autouse=True)
def _loggers_on(monkeypatch) -> None:
    for name in ("krater.azure", "krater.azure.client", "krater.azure.prices", "krater.azure.builder", "httpx"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
