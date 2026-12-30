"""The Patchwork app registry, for the shared command bar (needle).

It answers two questions, and the second is the one that matters for security:

  1. which apps this app's bar may ask, and
  2. which origins may read this app's search results, and which origins a
     result row may point at.

The file is vendored from patchworklabsorg/needle, next to the module and the
stylesheet it belongs with, and `scripts/check-vendored-needle.sh` hashes all
three. Do not edit it here: change it there and vendor again, so every app
agrees.

The environment is chosen on the server. The browser is given one list and
never picks its own peers.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from krater.config import Settings

#: The vendored registry. `krater/web/static/vendor/needle/` is served to the browser as well, which is
#: harmless: it is public in patchworklabsorg/needle too.
REGISTRY_PATH = Path(__file__).parent / "static" / "vendor" / "needle" / "apps.json"

#: Krater's own key in the registry. Everything else is a peer.
KEY = "krater"


def environment(settings: Settings) -> str:
    """Which block of the registry this deployment uses.

    Staging runs with `env=production` to get the production checks, so it needs its own switch
    (`KRATER_STAGING`). Reading `env` alone would give staging the production origins: its bar would ask
    the production apps, and production origins would be in staging's CORS allowlist.
    """
    if settings.staging:
        return "staging"
    if settings.env == "production":
        return "production"
    return "development"


@lru_cache(maxsize=1)
def _registry() -> dict:
    return json.loads(REGISTRY_PATH.read_text())


def apps(settings: Settings) -> list[dict]:
    """The list this app embeds in the page, for the environment it is running in."""
    return _registry().get("environments", {}).get(environment(settings), {}).get("apps", [])


def origins(settings: Settings) -> list[str]:
    """Every origin in this environment, Krater's own included. This is the CORS allowlist and the link
    allowlist. An origin that is not here cannot read a person's search results and cannot be linked to
    from a result row."""
    return [app["origin"] for app in apps(settings) if app.get("origin")]


def own_origin(settings: Settings) -> str | None:
    """Krater's origin for this environment, from the registry rather than from `settings.base_url`,
    which a tunnel or a proxy can make something else."""
    for app in apps(settings):
        if app.get("key") == KEY:
            return app.get("origin")
    return None


def peer_origins(settings: Settings) -> list[str]:
    """The peers' origins: everyone but Krater. What `connect-src` must allow."""
    mine = own_origin(settings)
    return [origin for origin in origins(settings) if origin != mine]


def allowed_origin(settings: Settings, origin: str | None) -> bool:
    """True when this origin may read a signed-in person's search results here.

    Compared as an exact string, never by suffix or prefix: `weave.patchworklabs.org.evil.example` ends
    with the right letters and is a different site.
    """
    if not origin:
        return False
    return origin in origins(settings)


def person_key(user_id: str | None) -> str:
    """What the bar stores its recent picks under: stable for this person in this browser, and nothing
    anywhere else.

    The picks carry the label and the hint of each row (a project's status, and from a peer a member's
    email and public id), so the next person to sign in at this browser must read none of them. The bar
    keeps a copy only while this value is the same, and removes it as soon as it is not (see needle's
    docs/PROTOCOL.md). A digest, not the id itself: equality is all the bar needs, and the value sits in
    localStorage where the page's own scripts can read it. Empty for nobody, and then nothing is stored.
    """
    if not user_id:
        return ""
    return hashlib.sha256(f"needle:{user_id}".encode()).hexdigest()[:16]


def page_json(settings: Settings) -> str:
    """What the page embeds: the apps for this environment and nothing else.

    A key starting with `$` is a note to whoever reads the registry, not a field. They are dropped here:
    the browser has no use for them, and they are the only part of the file written in prose.

    Krater's own entry loses its `search`, and keeps the rest. The bar asks this app through
    `local-search` and decides a peer by comparing the entry's origin with `window.location.origin`, so
    an entry with a `search` becomes a peer of Krater itself whenever the page is served anywhere other
    than the registry's origin: `127.0.0.1` in place of `localhost`, a tunnel, a preview host. The bar
    would then ask Krater over an origin that `connect-src` does not hold, show Krater twice and say one
    of them did not answer. The entry's `prefixes` stay, because a pasted Krater id is still Krater's.
    """
    trimmed = []
    for app in apps(settings):
        row = {key: value for key, value in app.items() if not key.startswith("$")}
        if row.get("key") == KEY:
            row.pop("search", None)
        trimmed.append(row)
    text = json.dumps({"apps": trimmed}, separators=(",", ":"))
    # The template writes this into a <script> block with `| safe`, so Jinja does not escape it. `</script>`
    # inside a string would close the block early; `\u003c` is the same string to JSON.parse and cannot.
    # Rails does this by default (ActiveSupport.escape_html_entities_in_json), which is why Weave's side
    # needs nothing.
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


__all__ = [
    "KEY",
    "REGISTRY_PATH",
    "allowed_origin",
    "apps",
    "environment",
    "origins",
    "own_origin",
    "page_json",
    "peer_origins",
    "person_key",
]
