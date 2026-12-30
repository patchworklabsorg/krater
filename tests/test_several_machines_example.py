"""examples/several-machines: the script and the definition file that the member guide tells people to copy."""

from __future__ import annotations

from pathlib import Path

import pytest

from krater.compute import definition_text

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "several-machines"
GUIDE = ROOT / "docs" / "guides" / "compute-jobs.md"


@pytest.mark.parametrize(("name", "language"), [("train.py", "python"), ("image.def", "singularity")])
def test_the_guide_shows_the_files_as_they_are(name: str, language: str):
    """The guide has them whole, so that a member can copy them from Help. The files are the ones that were tried."""
    content = (EXAMPLE / name).read_text(encoding="utf-8")

    assert f"```{language}\n{content}```\n" in GUIDE.read_text(encoding="utf-8")


def test_krater_takes_the_definition_file():
    assert definition_text.check((EXAMPLE / "image.def").read_text(encoding="utf-8")) == []
