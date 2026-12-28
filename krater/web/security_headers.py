"""`SecurityHeadersMiddleware`: browser-security response headers on every response.

Applied once, near the top of the middleware stack (see `krater.web.app`), so it covers ordinary page
renders, redirects, JSON responses (the screenshot widget's `fetch` calls), and error pages (403/404/500)
alike -- whatever comes back from `call_next` gets the same headers stamped on before it goes further out.

The CSP is the interesting one: `default-src 'self'` with no `'unsafe-inline'` anywhere, which is why
every template's JS lives in `krater/web/static/js/*.js` (loaded via `<script src>`) instead of an inline
`<script>` or an `on*=` attribute -- either would be silently blocked. The one deliberate exception is the
public origin of the S3-compatible object stores (`krater.storage.places`): the gallery's in `img-src` (thumbnails,
presigned `GET` URLs), `connect-src` (the screenshot widget's `fetch` straight to storage) and `form-action`
(belt-and-suspenders, in case that upload is ever a plain `<form>` post instead of `fetch`), and the compute store's in
`connect-src` (inputs go up and files come down by `fetch`) and `form-action` (Chrome holds a form's redirect to it too,
and an archived file's download is one). While a team can upload a SIF
(`krater.compute.sif_upload`), `connect-src` also has the store for job images.
"""

from __future__ import annotations

from urllib.parse import urlparse

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from krater.compute.sif_upload import possible as sif_uploads_possible
from krater.config import Settings
from krater.storage import places
from krater.web import command_bar

#: Locked down to nothing: this app embeds nothing and needs none of these.
_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"


def _origin(url: str) -> str | None:
    """`scheme://host[:port]` for `url`, or `None` if it isn't a usable absolute URL (e.g. unset, or a
    bare `fake` value from `KRATER_S3_MODE=fake`'s in-memory store, which never serves a browser-facing
    URL)."""
    if not url:
        return None
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _with_self(settings: Settings, *stores: str) -> str:
    """`'self'` and the origins that the files of `stores` come from and go to, each once."""
    origins = (_origin(url) for url in places.public_urls(settings, *stores))
    return " ".join(["'self'", *dict.fromkeys(origin for origin in origins if origin)])


def build_csp(settings: Settings) -> str:
    """The `Content-Security-Policy` header value for `settings`."""
    gallery = _with_self(settings, places.GALLERY)
    fetched = (places.GALLERY, places.COMPUTE, *((places.IMAGES,) if sif_uploads_possible(settings) else ()))
    connect_src = _with_self(settings, *fetched)
    # The ⌘K command bar asks each peer Patchwork app for its own rows, from the browser, with the person's
    # cookie for that app. Only the origins in the vendored registry for this environment, so staging never
    # reaches production (see krater.web.command_bar.environment).
    for peer in command_bar.peer_origins(settings):
        connect_src += f" {peer}"

    directives = [
        "default-src 'self'",
        f"img-src {gallery}",
        f"connect-src {connect_src}",
        f"form-action {_with_self(settings, places.GALLERY, places.COMPUTE)}",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "object-src 'none'",
    ]
    return "; ".join(directives)


def apply_security_headers(response: Response, settings: Settings) -> None:
    """Stamp CSP and friends onto `response` in place.

    Factored out of the middleware below so `krater.web.app`'s catch-all `Exception` handler can call it
    too: that handler ends up registered on Starlette's `ServerErrorMiddleware`, which sits *outside*
    every middleware this app adds (including `SecurityHeadersMiddleware`) -- an exception propagating up
    through `call_next` never gives the middleware a response to add headers to, so a 500 needs this
    applied directly instead.
    """
    response.headers["Content-Security-Policy"] = build_csp(settings)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = _PERMISSIONS_POLICY
    # CSP's `frame-ancestors` already does this for modern browsers; kept for older ones.
    response.headers["X-Frame-Options"] = "DENY"
    if settings.env == "production":
        # 2 years, subdomains included -- standard "submit to the HSTS preload list" numbers.
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"


def apply_no_store(request: Request, response: Response) -> None:
    """`Cache-Control: no-store` on a page rendered for a signed-in person.

    A page of one person's is still that person's page when it loads again later, out of the browser's
    back/forward cache or a proxy. Two people share a machine, the second signs in, presses Back far
    enough to reach the first person's page, and that page carries the first person's `person` value: the
    command bar then takes the recent-pick key back for them, and the second person's picks are gone (see
    patchworklabsorg/needle, docs/PROTOCOL.md, "Do not let a signed-in page be cached"). The rows
    themselves name projects and people.

    Only `text/html`, so `/static` keeps its `no-cache` revalidation and the two image routes keep the
    `private, max-age=600` they set on a presigned redirect, which is no page and holds no name.
    """
    if not request.session.get("user_id"):
        return
    if not response.headers.get("content-type", "").startswith("text/html"):
        return
    response.headers["Cache-Control"] = "no-store"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Stamps CSP and friends onto every response. See the module docstring."""

    def __init__(self, app, settings: Settings) -> None:
        super().__init__(app)
        self._settings = settings

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        apply_security_headers(response, self._settings)
        apply_no_store(request, response)
        return response


__all__ = ["SecurityHeadersMiddleware", "apply_no_store", "apply_security_headers", "build_csp"]
