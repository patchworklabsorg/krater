"""A limit on what one request may send.

Nothing big comes through Krater itself: images, job files and logs go straight to storage through presigned URLs, and
what's left is forms and JSON. Without a limit, anyone who can reach the site (no sign-in needed: the runner's, the
partner agent's and Slack's endpoints read the body before they can check who sent it) could make the web process hold
as much as the proxy in front lets through, for each request.
"""

from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Far over the largest real request: a runner naming 1,000 files of 512 characters each is about 600 KB.
MAX_BODY_BYTES = 4 * 1024 * 1024
TOO_LARGE = "That's too much to send at once: Krater takes up to 4 MB in one go."


class BodyLimitMiddleware:
    """Refuses, with a 413, to read a body over `MAX_BODY_BYTES`: at once when the request says its size, else as soon
    as that much has come. It raises where the route reads the body, so the app's own error handling answers. Added
    innermost: outside the app's exception handlers nothing would turn the exception into a response."""

    def __init__(self, app: ASGIApp, *, limit: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next((value for name, value in scope["headers"] if name == b"content-length"), b"")
        too_large = declared.isdigit() and int(declared) > self.limit
        seen = 0

        async def limited() -> Message:
            nonlocal seen
            if too_large:
                raise HTTPException(status_code=413, detail=TOO_LARGE)
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > self.limit:
                raise HTTPException(status_code=413, detail=TOO_LARGE)
            return message

        await self.app(scope, limited, send)


__all__ = ["MAX_BODY_BYTES", "TOO_LARGE", "BodyLimitMiddleware"]
