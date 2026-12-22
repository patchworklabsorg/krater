"""A script with a syntax error doesn't run at all, and no page says so: check that each one parses."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import krater.web

SCRIPTS = sorted((Path(krater.web.__file__).parent / "static" / "js").glob("*.js"))


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to read the scripts")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda script: script.name)
def test_the_script_parses(script: Path) -> None:
    checked = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True, timeout=60)
    assert checked.returncode == 0, checked.stderr
