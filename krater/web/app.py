"""The FastAPI application factory: `create_app()`.

Run with: `uv run uvicorn krater.web.app:create_app --factory --reload`
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError, SQLAlchemyError
from sqlalchemy.orm import object_session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from krater.config import get_settings
from krater.services.errors import NotAllowed, NotFound
from krater.storage import StorageError
from krater.web.body_limit import BodyLimitMiddleware
from krater.web.logging_config import configure_logging, request_id_var
from krater.web.rate_limit import RateLimitMiddleware
from krater.web.request_id import RESPONSE_HEADER as REQUEST_ID_HEADER
from krater.web.request_id import RequestIdMiddleware
from krater.web.routers import (
    account,
    admin,
    admin_activity,
    admin_archives,
    admin_drafts,
    admin_images,
    admin_tests,
    api,
    auth,
    builds,
    compute,
    compute_admin,
    definitions,
    funders,
    gallery,
    help_pages,
    image_registry,
    inputs,
    job_shell,
    job_tools,
    pages,
    partner_agent,
    past_projects,
    pricing,
    projects,
    reviews,
    runner,
    search,
    sifs,
    slack_interactions,
    stash_events,
    stats,
    updates,
)
from krater.web.security_headers import SecurityHeadersMiddleware, apply_security_headers
from krater.web.templates import templates
from krater.worker.app import app as procrastinate_app

STATIC_DIR = Path(__file__).parent / "static"


class RevalidatedStaticFiles(StaticFiles):
    """`/static`, with `Cache-Control: no-cache`: a browser keeps its copy but asks first (a 304 when nothing changed).
    The URLs carry no version, so without it a browser could keep running last week's script against this week's
    page: a form field the new page hides until its script shows it would never appear."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


SESSION_COOKIE_NAME = "krater_session"
_HTML_ERROR_PAGES = {
    403: "errors/403.html",
    404: "errors/404.html",
    413: "errors/400.html",
    503: "errors/503.html",
}


def _recover_session(request: Request) -> None:
    """End the request's failed transaction, so an error page can still read the signed-in user for its header: after
    a failed write, every read on the same session fails too, and the page would be a second error."""
    user = getattr(request.state, "nav_user", None)
    session = object_session(user) if user is not None else None
    if session is not None:
        try:
            session.rollback()
        except SQLAlchemyError:
            request.state.nav_user = None  # the database is gone: a page without the admin links
    elif user is not None and sa.inspect(user).expired_attributes:
        # The request's session is closed by now (`get_session`), and closing it after a failed write made it forget
        # what it had read. The header then goes by what the session cookie remembers (`nav_is_admin`).
        request.state.nav_user = None


_STORAGE_DOWN = "Krater's file storage didn't answer. Try again in a minute."
_UNREADABLE = "Krater couldn't read part of what you sent."
_UNSTORABLE = "Something you sent can't be saved: a number that's far too large, or a hidden character in some text."


def _is_api(request: Request) -> bool:
    """The CLI's API (`krater.web.routers.api`) answers in JSON, never with the site's error pages."""
    return request.url.path.startswith("/api/")


logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    del app
    # Opens the procrastinate connector's own connection pool, so routers can defer jobs (e.g. Slack
    # channel/message work) with a plain synchronous `Task.defer(...)` -- see krater/worker/app.py.
    procrastinate_app.open()
    try:
        yield
    finally:
        procrastinate_app.close()


def _cli_version() -> str | None:
    """The CLI version in this checkout (`cli/src/krater_cli/__init__.py`, copied into the image), if it's there."""
    path = Path(__file__).resolve().parents[2] / "cli" / "src" / "krater_cli" / "__init__.py"
    try:
        found = re.search(r'__version__ = "([0-9.]+)"', path.read_text(encoding="utf-8"))
    except OSError:
        return None
    return found[1] if found else None


CLI_LATEST = _cli_version()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings)

    # The interactive API docs list every route, the policy hook and Slack endpoints included; nobody needs
    # them in production.
    api_docs = settings.env != "production"
    app = FastAPI(
        title="Krater",
        lifespan=_lifespan,
        docs_url="/docs" if api_docs else None,
        redoc_url="/redoc" if api_docs else None,
        openapi_url="/openapi.json" if api_docs else None,
    )

    # Middleware order matters here (see each middleware's own docstring):
    #  - `RequestIdMiddleware` outermost, so every log line from everything inside it -- including
    #    session handling and the security-headers pass -- carries the same request id.
    #  - `SessionMiddleware` next, so `request.session` is populated before `RateLimitMiddleware` (which
    #    keys general POSTs by signed-in user id when there is one) ever needs it.
    #  - `SecurityHeadersMiddleware` stamps every response, including a 429 from the rate limiter below
    #    it or a 403/404/500 from the exception handlers further in.
    #  - `RateLimitMiddleware` close to the actual routes.
    #  - `BodyLimitMiddleware` innermost: it raises where a route reads the body, inside the exception handlers.
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(RateLimitMiddleware, settings=settings)
    app.add_middleware(SecurityHeadersMiddleware, settings=settings)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie=SESSION_COOKIE_NAME,
        max_age=settings.session_cookie_max_age_seconds,
        same_site="lax",
        https_only=settings.env == "production",
    )
    app.add_middleware(RequestIdMiddleware)

    app.mount("/static", RevalidatedStaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(pages.router)
    app.include_router(auth.router)
    app.include_router(projects.router)
    app.include_router(updates.router)
    app.include_router(reviews.router)
    app.include_router(admin.router)
    app.include_router(admin_activity.router)
    app.include_router(admin_archives.router)
    app.include_router(admin_drafts.router)
    app.include_router(stats.router)
    app.include_router(past_projects.router)
    app.include_router(admin_images.router)
    app.include_router(funders.router)
    app.include_router(account.router)
    app.include_router(compute_admin.router)
    app.include_router(admin_tests.router)
    # Before `compute`, whose /projects/{id}/compute/{job}/{action} would take /admin-access.
    app.include_router(job_tools.router)  # before the next: its /compute/compare is no job's id
    app.include_router(compute.router)
    app.include_router(runner.router)
    app.include_router(partner_agent.router)
    app.include_router(job_shell.router)
    app.include_router(image_registry.router)
    app.include_router(builds.router)
    app.include_router(definitions.router)
    app.include_router(sifs.router)
    app.include_router(inputs.router)
    app.include_router(gallery.router)
    app.include_router(pricing.router)
    app.include_router(help_pages.router)
    app.include_router(search.router)
    app.include_router(slack_interactions.router)
    app.include_router(stash_events.router)
    app.include_router(api.router)

    @app.middleware("http")
    async def _cli_latest(request: Request, call_next):
        # The newest `krater` this Krater knows, so an older CLI can say it's out of date (`krater_cli.newer`).
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/") and CLI_LATEST:
            response.headers["X-Krater-CLI-Latest"] = CLI_LATEST
        return response

    @app.exception_handler(NotAllowed)
    def _handle_not_allowed(request: Request, exc: NotAllowed):
        if _is_api(request):
            return JSONResponse({"error": exc.message}, status_code=403)
        return templates.TemplateResponse(request, "errors/403.html", {"reason": exc.message}, status_code=403)

    @app.exception_handler(DataError)
    def _handle_unstorable_input(request: Request, exc: DataError):
        # Postgres refused a value itself: a NUL character in a text field, or a number past its column's range. The
        # forms catch the likely ones; this is the rest, and it's the input that's wrong, not Krater.
        logger.warning("refused input %s %s: %s", request.method, request.url.path, type(exc.orig).__name__)
        _recover_session(request)
        if _is_api(request) or "text/html" not in request.headers.get("accept", ""):
            return JSONResponse({"error": _UNSTORABLE}, status_code=400)
        return templates.TemplateResponse(request, "errors/400.html", {"reason": _UNSTORABLE}, status_code=400)

    @app.exception_handler(NotFound)
    def _handle_not_found(request: Request, exc: NotFound):
        if _is_api(request):
            return JSONResponse({"error": exc.message}, status_code=404)
        return templates.TemplateResponse(request, "errors/404.html", status_code=404)

    # Most routes answer this themselves, with the page still up; this is for a click that needs storage and nothing
    # else, such as a file's download link.
    @app.exception_handler(StorageError)
    def _handle_storage_down(request: Request, exc: StorageError):
        logger.warning("storage failed %s %s: %s", request.method, request.url.path, exc)
        if "text/html" in request.headers.get("accept", "") and not _is_api(request):
            return templates.TemplateResponse(request, "errors/503.html", {"message": _STORAGE_DOWN}, status_code=503)
        return JSONResponse({"error": _STORAGE_DOWN}, status_code=503)

    # FastAPI answers a parameter it can't read (a mangled link's id, a number that isn't one) with a list of its own
    # terms, in JSON.
    @app.exception_handler(RequestValidationError)
    async def _handle_unreadable_request(request: Request, exc: RequestValidationError):
        in_path = any(error["loc"][:1] == ("path",) for error in exc.errors())
        if _is_api(request):
            message = "There's no such thing: check the id." if in_path else _UNREADABLE
            return JSONResponse({"error": message}, status_code=404 if in_path else 422)
        if "text/html" not in request.headers.get("accept", ""):
            return await request_validation_exception_handler(request, exc)
        if in_path:
            return templates.TemplateResponse(request, "errors/404.html", status_code=404)
        return templates.TemplateResponse(request, "errors/400.html", {"reason": _UNREADABLE}, status_code=400)

    # Unknown URLs and the auth dependencies' 403s are plain `HTTPException`s, which FastAPI renders as
    # JSON. Browsers get the site's error pages instead; API callers (runners on rented machines, Slack,
    # the estimator's fetch) don't ask for HTML, so they keep the JSON body.
    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException):
        if _is_api(request):  # the CLI's API: always JSON, `{"error": ...}`
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        if exc.status_code in _HTML_ERROR_PAGES and "text/html" in request.headers.get("accept", ""):
            return templates.TemplateResponse(
                request,
                _HTML_ERROR_PAGES[exc.status_code],
                {"reason": exc.detail, "status": exc.status_code},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    def _handle_unexpected_error(request: Request, exc: Exception):
        # This runs outside `RequestIdMiddleware` (see below), which has already reset the request id by now;
        # put it back from `request.state` (shared with the middleware through the ASGI scope) for this line.
        request_id = getattr(request.state, "request_id", None)
        token = request_id_var.set(request_id)
        try:
            logger.exception("unhandled exception handling %s %s", request.method, request.url.path)
        finally:
            request_id_var.reset(token)
        # Outside production, let it propagate: local dev/tests want the real traceback, not a page
        # asking them to look at logs that are, in this case, right there in the terminal.
        if get_settings().env != "production":
            raise exc
        if _is_api(request):  # the CLI reads `{"error": ...}`, and shows it
            message = "Something went wrong in Krater. It's been logged; try again in a minute."
            if request_id:
                message += f" If you report it, include this reference: {request_id}"
            response = JSONResponse({"error": message}, status_code=500)
        else:
            _recover_session(request)
            response = templates.TemplateResponse(
                request, "errors/500.html", {"request_id": request_id}, status_code=500
            )
        if request_id:
            response.headers[REQUEST_ID_HEADER] = request_id
        # This handler runs on Starlette's `ServerErrorMiddleware`, outside `SecurityHeadersMiddleware` --
        # see `apply_security_headers`'s docstring for why it has to be called directly here too.
        apply_security_headers(response, get_settings())
        return response

    return app
