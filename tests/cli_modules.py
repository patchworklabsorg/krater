"""The `krater` command's own modules, for tests that keep Krater in step with it. It is a package of its own, which
isn't installed here."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

SOURCE = str(Path(__file__).resolve().parents[1] / "cli" / "src")


def cli_module(name: str) -> ModuleType:
    """`krater_cli.<name>`."""
    if SOURCE not in sys.path:
        sys.path.append(SOURCE)
    return importlib.import_module(f"krater_cli.{name}")
