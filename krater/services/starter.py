"""The starter job as a folder to download: what `krater init --project <this one>` writes (`examples/starter`)."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

from krater.models import Project

FOLDER = Path(__file__).resolve().parents[2] / "examples" / "starter"
#: The folder in the ZIP file, named as `krater init` does.
NAME = "krater-starter"
_PROJECT = re.compile(r'^project = "your-project"', re.MULTILINE)


def as_zip(project: Project) -> bytes:
    """The starter's files, with `project` in its job.toml by its id."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(FOLDER.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if path.name == "job.toml":
                text = _PROJECT.sub(f'project = "{project.id}"', text, count=1)
            archive.writestr(f"{NAME}/{path.relative_to(FOLDER).as_posix()}", text)
    return packed.getvalue()


__all__ = ["NAME", "as_zip"]
