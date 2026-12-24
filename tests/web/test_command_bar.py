"""The app registry behind the shared ⌘K command bar.

It is vendored from patchworklabsorg/needle and is both the list of apps Krater's bar may ask and the
allowlist of origins that may read a person's search results here, so a mistake in it is a security
mistake.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.web import command_bar

ENVIRONMENTS = ("production", "staging", "development")


def test_the_registry_is_the_vendored_copy() -> None:
    """Not a second copy in Krater's own config. The vendored one is under the hash check that
    `scripts/check-vendored-needle.sh` runs, so an edit to it fails the build; a copy anywhere else could
    widen CORS quietly."""
    parts = command_bar.REGISTRY_PATH.parts

    assert parts[-3:] == ("vendor", "needle", "apps.json")
    assert (command_bar.REGISTRY_PATH.parent / "NEEDLE-VERSION").exists()


class TestEnvironment:
    """Staging runs with `env=production` to get the production checks. If the environment came from `env`
    alone, staging would embed production's origins: its bar would ask the production apps, and production
    origins would be in staging's CORS allowlist. So this is a security check, not a tidiness one."""

    def test_staging_wins_over_env(self, monkeypatch) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "env", "production")
        monkeypatch.setattr(settings, "staging", True)

        assert command_bar.environment(settings) == "staging"

    def test_production_only_when_not_staging(self, monkeypatch) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "env", "production")
        monkeypatch.setattr(settings, "staging", False)

        assert command_bar.environment(settings) == "production"

    @pytest.mark.parametrize("env", ["development", "test"])
    def test_everything_else_is_development(self, monkeypatch, env: str) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "env", env)
        monkeypatch.setattr(settings, "staging", False)

        assert command_bar.environment(settings) == "development"


def _apps(environment: str) -> list[dict]:
    return command_bar._registry()["environments"][environment]["apps"]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_every_app_names_a_key_and_an_origin(environment: str) -> None:
    apps = _apps(environment)

    assert apps
    for app in apps:
        assert app["key"]
        assert app["origin"].startswith(("http://", "https://"))


def test_the_environments_share_no_origin() -> None:
    """One shared origin would let a staging bar read production results, or the other way round."""
    lists = {environment: [app["origin"] for app in _apps(environment)] for environment in ENVIRONMENTS}

    for environment, origins in lists.items():
        others = {origin for name, group in lists.items() if name != environment for origin in group}
        assert not set(origins) & others, environment


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_krater_is_in_every_environment(monkeypatch, environment: str) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "staging", environment == "staging")
    if environment == "development":
        monkeypatch.setattr(settings, "env", "development")

    own = command_bar.own_origin(settings)

    assert own
    assert own not in command_bar.peer_origins(settings)
    assert own in command_bar.origins(settings)


class TestAllowedOrigin:
    def test_allows_every_app_in_this_environment(self) -> None:
        settings = get_settings()

        for origin in command_bar.origins(settings):
            assert command_bar.allowed_origin(settings, origin), origin

    @pytest.mark.parametrize(
        "origin",
        [
            None,
            "",
            "https://evil.example",
            # Ends with the right letters and is a different site. This is why the check is an exact
            # string and never a suffix.
            "https://weave.patchworklabs.org.evil.example",
            # Right host, wrong port: an origin is scheme, host and port.
            "http://localhost:9999",
        ],
    )
    def test_refuses_anything_else(self, origin: str | None) -> None:
        assert not command_bar.allowed_origin(get_settings(), origin)

    def test_refuses_an_origin_from_another_environment(self, monkeypatch) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "staging", False)
        monkeypatch.setattr(settings, "env", "production")
        production = command_bar.origins(settings)
        monkeypatch.setattr(settings, "staging", True)

        for origin in production:
            assert not command_bar.allowed_origin(settings, origin), origin


def test_the_page_gets_the_apps_and_nothing_else() -> None:
    settings = get_settings()
    page = json.loads(command_bar.page_json(settings))

    assert list(page) == ["apps"]
    assert [app["key"] for app in page["apps"]] == [app["key"] for app in command_bar.apps(settings)]
    assert [app["origin"] for app in page["apps"]] == command_bar.origins(settings)


def test_the_page_carries_no_notes() -> None:
    """A key starting with `$` is a note to whoever reads the registry, in prose. The browser has no use
    for it, and one of them names a `PTN-` site code, which no page may say."""
    page = json.loads(command_bar.page_json(get_settings()))

    assert not [key for app in page["apps"] for key in app if key.startswith("$")]
    assert any(key.startswith("$") for app in command_bar.apps(get_settings()) for key in app)


def test_the_csp_lets_the_bar_reach_every_peer(client: TestClient) -> None:
    csp = client.get("/").headers["Content-Security-Policy"]
    connect = next(part for part in csp.split("; ") if part.startswith("connect-src "))

    for peer in command_bar.peer_origins(get_settings()):
        assert peer in connect, peer


def test_the_page_embeds_json_the_browser_can_parse(client: TestClient, login_as) -> None:
    """Jinja escapes by default, and an escaped `&#34;` is not JSON: the bar would silently get no peers at
    all. The template says `| safe`, so this is the test that keeps it saying it."""
    login_as("PWLMEMBERONE")

    page = client.get("/").text
    block = page.split("data-command-bar-registry>")[1].split("</script>")[0]

    assert "&#34;" not in block
    assert [app["key"] for app in json.loads(block)["apps"]] == [app["key"] for app in command_bar.apps(get_settings())]


def test_the_page_cannot_close_the_script_block(client: TestClient, login_as, monkeypatch) -> None:
    """`| safe` means Jinja does not escape, so the JSON must escape `<` itself, or a registry string
    holding `</script>` would end the block and the rest would render as HTML."""
    settings = get_settings()
    hostile = [{"key": "weave", "name": "</script><img src=x>", "origin": "http://localhost:3000"}]
    monkeypatch.setattr(command_bar, "apps", lambda _settings: hostile)

    text = command_bar.page_json(settings)

    assert "</script>" not in text
    assert json.loads(text)["apps"][0]["name"] == "</script><img src=x>"


def test_the_page_does_not_let_krater_be_its_own_peer() -> None:
    """The bar asks this app through `local-search` and calls an entry a peer when its origin is not
    `window.location.origin`. Krater's own entry with a `search` in it becomes a peer of Krater whenever the
    page is served anywhere else: `127.0.0.1` for `localhost`, a tunnel, a preview host. The rest of the
    entry stays, because a pasted Krater id is still Krater's."""
    page = json.loads(command_bar.page_json(get_settings()))
    own = next(app for app in page["apps"] if app["key"] == command_bar.KEY)

    assert "search" not in own
    assert "search" in next(app for app in command_bar.apps(get_settings()) if app["key"] == command_bar.KEY)
    assert all("search" in app for app in page["apps"] if app["key"] != command_bar.KEY)
    assert own["origin"] == command_bar.own_origin(get_settings())


def test_the_person_key_is_stable_and_is_not_the_id() -> None:
    """The bar stores it in localStorage, where the page's own scripts read it, and only compares it with
    itself. A digest gives it everything it needs and says nothing about the person."""
    user_id = "5f6f0a2c-6a6b-4b5a-9a1e-3f1d6c9b2e77"

    assert command_bar.person_key(user_id) == command_bar.person_key(user_id)
    assert command_bar.person_key(user_id) != command_bar.person_key(user_id[:-1] + "8")
    assert user_id not in command_bar.person_key(user_id)
    assert command_bar.person_key(None) == ""
    assert command_bar.person_key("") == ""


def test_the_page_names_the_person_for_the_recent_picks(client: TestClient, login_as) -> None:
    """Without the attribute the bar keeps no recent picks at all, and warns in the console. With the wrong
    one it would keep the last person's."""
    user = login_as("PWLMEMBERONE")

    page = client.get("/").text

    assert f'person="{command_bar.person_key(str(user.id))}"' in page


def test_the_vendored_copy_reads_the_person_attribute() -> None:
    """The page sets `person`, and only a copy of needle from v0.1.3 or later reads it. On an older copy
    the attribute is ignored, one list is kept for the whole browser, every hash check still passes and
    nothing warns, so this is the one check that catches a copy vendored out of order."""
    needle_js = (command_bar.REGISTRY_PATH.parent / "needle.js").read_text()

    assert 'getAttribute("person")' in needle_js
    assert "forgetRecent" in needle_js


def test_a_signed_in_page_may_not_be_cached(client: TestClient, login_as) -> None:
    """The page carries `person`, so a copy of it that loads again later carries the person it was
    rendered for. The second person at that browser would lose their recent picks to it, and a pick they
    made on it would be stored under the first person (needle, docs/PROTOCOL.md)."""
    login_as("PWLMEMBERONE")

    assert client.get("/").headers["Cache-Control"] == "no-store"


def test_a_signed_out_page_keeps_whatever_it_had(client: TestClient) -> None:
    """The sign-in page names nobody, so there is nothing on it to keep out of a cache."""
    response = client.get("/login")

    assert response.status_code == 200
    assert response.headers.get("Cache-Control") != "no-store"


def test_the_assets_keep_their_revalidation(client: TestClient, login_as) -> None:
    """`no-store` is for the pages. An asset holds no person's name, and `/static` answers `no-cache`, so
    the browser keeps its copy and asks first. A rule by session alone would have thrown that away."""
    login_as("PWLMEMBERONE")

    response = client.get("/static/css/command-bar.css")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-cache"
