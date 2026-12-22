"""Reading posted forms: the form itself, and small parsing helpers for fields that aren't a plain string."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from starlette.datastructures import FormData


async def _posted_form(request: Request) -> FormData:
    return await request.form()


# The posted form, read on the event loop, for handlers that need more than `Form()` fields. Take `form: PostedForm` in
# a plain `def` handler rather than awaiting `request.form()` in an `async def` one: FastAPI runs `def` handlers in its
# threadpool, so a slow database, Weave, Stash or storage call holds up only its own request. On the event loop it
# froze every request to the web process, /healthz included (production, 2026-12-14).
PostedForm = Annotated[FormData, Depends(_posted_form)]


def parse_tags(raw: str) -> list[str]:
    """Split a comma-separated tags field into a clean list: trimmed, empties dropped."""
    return [tag.strip() for tag in raw.split(",") if tag.strip()]


__all__ = ["PostedForm", "parse_tags"]
