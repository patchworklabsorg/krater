"""No route runs on the event loop. Every handler does blocking work (the database at least), and on the event loop
that freezes every other request to the web process: a 16.6 s storage listing did, in production, on 2026-12-14."""

from __future__ import annotations

import inspect

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient


def _routes(app):
    """Every `APIRoute` of `app`, included routers' too."""
    pending, found = list(app.routes), []
    while pending:
        route = pending.pop()
        if isinstance(route, APIRoute):
            found.append(route)
        inner = getattr(route, "original_router", None) or getattr(route, "app", None)
        pending.extend(getattr(inner, "routes", None) or [])
    return found


def test_every_handler_runs_in_the_threadpool(client: TestClient) -> None:
    routes = _routes(client.app)
    assert len(routes) > 100  # the walk above still finds them

    on_the_loop = sorted(f"{r.path} ({r.endpoint.__name__})" for r in routes if inspect.iscoroutinefunction(r.endpoint))

    assert on_the_loop == [], "Make these plain `def`: take the body with `PostedForm` (or the router's JSON body)."
