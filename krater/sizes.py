"""How Krater writes a file's size."""

from __future__ import annotations


def format_size(size_bytes: int) -> str:
    """A file size for people: 812 bytes, 3.4 KB, 70.0 MB, 1.2 GB (powers of 1024)."""
    if size_bytes < 1024:
        return "1 byte" if size_bytes == 1 else f"{size_bytes} bytes"
    for unit in ("KB", "MB", "GB"):
        size_bytes /= 1024
        if size_bytes < 1024 or unit == "GB":
            return f"{size_bytes:.1f} {unit}"
    raise AssertionError("unreachable")
