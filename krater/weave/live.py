"""`LiveWeaveClient`: OIDC sign-in and the directory API against a real Weave.

Discovery and the JWKS are fetched once per process and cached. id_tokens are RS256, verified against
that JWKS with `joserfc` (signature, `iss`, `aud`, `exp`, `nonce`); PKCE is S256, as Weave requires.

The directory API is called with an access token from Krater's own OAuth app (the client_credentials
grant, scope `directory`). The token is cached until shortly before it expires, and refetched once if
Weave answers 401. A second client_credentials token, scope `quilt`, is what Krater shows Quilt (see
`quilt_token`), a third, scope `stash`, is what it shows Stash (`stash_token`), and a fourth, scope `reports`, asks
Weave to email a monthly report (`send_report`); each scope has its own cache
entry. `get_user` answers are cached for a short TTL to absorb
bursts of lookups from page views; `get_user(fresh=True)`, which every state-changing action uses, skips that
cache. See `docs/weave-integration.md` for the full contract.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import time
from urllib.parse import quote, urlencode

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from joserfc.jwt import JWTClaimsRegistry

from krater.config import Settings
from krater.http_client import api_client
from krater.weave.cache import MISSING, TTLCache
from krater.weave.errors import WeaveAuthError, WeaveReportRefused, WeaveUnavailableError
from krater.weave.roles import RoleMapping
from krater.weave.types import ReportEmail, ReportReceipt, WeaveIdentity, WeaveUser

logger = logging.getLogger(__name__)

SCOPES = "openid profile email groups roles slack patches"

#: The scope Krater asks for on its client_credentials token for the directory API.
DIRECTORY_SCOPE = "directory"

#: The scope Krater asks for on its client_credentials token for Quilt's patch API.
QUILT_SCOPE = "quilt"

#: The scope Krater asks for on its client_credentials token for Stash's archive API.
STASH_SCOPE = "stash"

#: The scope Krater asks for on its client_credentials token to have Weave email a monthly report.
REPORTS_SCOPE = "reports"

#: How long a `get_user` answer is trusted before re-fetching. Page views only: `fresh=True` lookups ignore it.
DIRECTORY_CACHE_TTL_SECONDS = 60.0

#: Refetch the client_credentials token this long before Weave says it expires.
TOKEN_EXPIRY_MARGIN_SECONDS = 30.0

#: Used when the token response has no usable `expires_in`.
DEFAULT_TOKEN_LIFETIME_SECONDS = 300.0
#: How long a checked CLI token is trusted before asking Weave again (never past the token's own expiry).
CLI_TOKEN_CACHE_SECONDS = 60.0
CLI_TOKEN_CACHE_MAX = 2000


def _pkce_code_challenge_s256(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class LiveWeaveClient:
    """A `WeaveClient` backed by a real Weave over HTTP. `http_client` is injectable for tests
    (`httpx.MockTransport`); production code leaves it out and gets a real `httpx.Client`."""

    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._http = http_client if http_client is not None else api_client(timeout_seconds=10.0, connect_retries=1)
        self._roles = RoleMapping.from_settings(settings)
        self._discovery_doc: dict | None = None
        self._jwk_set: KeySet | None = None
        # client_credentials tokens by scope: (token, monotonic time to refetch at).
        self._service_tokens: dict[str, tuple[str, float]] = {}
        self._directory_cache: TTLCache[str, WeaveUser | None] = TTLCache(DIRECTORY_CACHE_TTL_SECONDS)
        # CLI tokens already checked, by their sha256: (sub, monotonic time to check again at).
        self._cli_tokens: dict[str, tuple[str, float]] = {}
        # Whether the patch-role list's 403/404 was logged (once per process: it stays so until Weave is set up).
        self._patch_list_warned = False

    # -- OIDC ------------------------------------------------------------------------------------

    def authorization_url(self, *, state: str, nonce: str, code_verifier: str, redirect_uri: str) -> str:
        endpoint = self._discovery()["authorization_endpoint"]
        params = {
            "response_type": "code",
            "client_id": self._settings.weave_client_id,
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": _pkce_code_challenge_s256(code_verifier),
            "code_challenge_method": "S256",
        }
        return f"{endpoint}?{urlencode(params)}"

    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str, nonce: str) -> WeaveIdentity:
        token_endpoint = self._discovery()["token_endpoint"]
        try:
            response = self._http.post(
                token_endpoint,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": self._settings.weave_client_id,
                    "client_secret": self._settings.weave_client_secret,
                    "code_verifier": code_verifier,
                },
            )
        except httpx.HTTPError as exc:
            raise WeaveUnavailableError("could not reach Weave's token endpoint") from exc

        # 429: Weave's per-IP throttle on /oauth (every member's code exchange comes from Krater's one address),
        # so it means "try again shortly", not "this sign-in is bad".
        if response.status_code >= 500 or response.status_code == 429:
            raise WeaveUnavailableError(f"Weave's token endpoint returned {response.status_code}")
        if response.status_code != 200:
            raise WeaveAuthError(f"token exchange failed: {response.status_code} {response.text}")

        id_token = self._object(response).get("id_token")
        if not id_token:
            raise WeaveAuthError("token response had no id_token")

        return self._verify_id_token(id_token, nonce=nonce)

    def _discovery(self) -> dict:
        if self._discovery_doc is None:
            self._discovery_doc = self._get_json(f"{self._settings.weave_issuer}/.well-known/openid-configuration")
        return self._discovery_doc

    def _jwks(self) -> KeySet:
        if self._jwk_set is None:
            jwks_uri = self._discovery()["jwks_uri"]
            self._jwk_set = KeySet.import_key_set(self._get_json(jwks_uri))
        return self._jwk_set

    def _get_json(self, url: str) -> dict:
        try:
            response = self._http.get(url)
        except httpx.HTTPError as exc:
            raise WeaveUnavailableError(f"could not reach Weave at {url}") from exc
        if response.status_code != 200:
            raise WeaveUnavailableError(f"Weave returned {response.status_code} for {url}")
        return self._object(response)

    @staticmethod
    def _object(response: httpx.Response) -> dict:
        """The JSON object in `response`. Anything else (a proxy's HTML error page) counts as Weave being down."""
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise WeaveUnavailableError(f"Weave's answer at {response.request.url.path} wasn't a JSON object")
        return body

    def _decode(self, id_token: str) -> jwt.Token:
        """The token, its signature checked with Weave's keys. A check that fails is made once more with freshly
        fetched keys: Weave may have changed its signing key since Krater cached them, which would otherwise stop
        every sign-in until a restart."""
        for refetched in (False, True):
            if refetched:
                self._jwk_set = None
            try:
                return jwt.decode(id_token, self._jwks(), algorithms=["RS256"])
            except (JoseError, ValueError) as exc:
                if refetched:
                    raise WeaveAuthError(f"id_token failed signature/decoding checks: {exc}") from exc
        raise AssertionError("unreachable: the second try returns or raises")

    def _verify_id_token(self, id_token: str, *, nonce: str) -> WeaveIdentity:

        token = self._decode(id_token)

        registry = JWTClaimsRegistry(
            iss={"essential": True, "value": self._settings.weave_issuer},
            aud={"essential": True, "value": self._settings.weave_client_id},
            exp={"essential": True},
            nonce={"essential": True, "value": nonce},
        )
        try:
            registry.validate(token.claims)
        except JoseError as exc:
            raise WeaveAuthError(f"id_token claims failed validation: {exc}") from exc

        claims = token.claims
        return WeaveIdentity(
            sub=claims["sub"],
            name=_string(claims.get("name")),
            email=_string(claims.get("email")),
            email_verified=claims.get("email_verified") is True,
            slack_id=_string(claims.get("slack_id")) or None,
            slack_member=_optional_bool(claims.get("slack_member")),
            roles=self._roles.krater_roles(
                roles=claims.get("roles"), groups=claims.get("groups"), patches=claims.get("patches")
            ),
        )

    # -- Directory -------------------------------------------------------------------------------

    def get_user(self, sub: str, *, fresh: bool = False) -> WeaveUser | None:
        if not fresh:
            cached = self._directory_cache.get(sub)
            if cached is not MISSING:
                return cached

        response = self._directory_get(f"/api/v1/directory/users/{quote(sub, safe='')}")
        if response.status_code == 404:
            user: WeaveUser | None = None
        else:
            user = self._parse_user(self._directory_json(response))

        self._directory_cache.set(sub, user)
        return user

    def list_users_with_role(self, role: str) -> list[WeaveUser]:
        """The union of the users who hold `role` as an app role and those who hold it as a patch role in Krater's
        patch, by `sub`, sorted by `sub` (docs/weave-integration.md, "Patch roles")."""
        key = self._roles.weave_role_key(role)
        response = self._directory_get("/api/v1/directory/users", params={"role": key})
        if response.status_code == 404:
            # Weave answers 404 for a role that isn't defined on (or linked to) the Krater app.
            logger.warning("Weave's directory doesn't know Krater role key %r; treating it as nobody", key)
            users: dict[str, WeaveUser] = {}
        else:
            users = {user.sub: user for user in self._user_list(response)}
        for user in self._list_users_with_patch_role(role):
            users.setdefault(user.sub, user)
        return [users[sub] for sub in sorted(users)]

    def _list_users_with_patch_role(self, role: str) -> list[WeaveUser]:
        patch, key = self._roles.patch_slug, self._roles.patch_role_key(role)
        response = self._directory_get(
            "/api/v1/directory/users", params={"patch": patch, "patch_role": key}, passthrough=(403,)
        )
        if response.status_code in (403, 404):
            # 403: the Krater app's scopes don't list `patches` yet. 404: the app isn't linked to the patch, or the
            # patch has no such role. Both are the state before Weave's setup is done, so the app-role list stands.
            if not self._patch_list_warned:
                self._patch_list_warned = True
                logger.warning(
                    "Weave's directory refused to list patch %r role %r (%s): link the Krater app to the patch, "
                    "add `patches` to its scopes, and create the role. Listing by app role only.",
                    patch,
                    key,
                    response.status_code,
                )
            return []
        return self._user_list(response)

    def _user_list(self, response: httpx.Response) -> list[WeaveUser]:
        data = self._directory_json(response)
        entries = data.get("users") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise WeaveUnavailableError("Weave's directory returned a malformed user list")
        return [self._parse_user(entry) for entry in entries]

    def _directory_get(
        self, path: str, *, params: dict[str, str] | None = None, passthrough: tuple[int, ...] = ()
    ) -> httpx.Response:
        """A directory GET. 200 and 404 come back, and so does any status in `passthrough`; anything else raises."""
        base = (self._settings.weave_api_base_url or self._settings.weave_issuer).rstrip("/")
        url = f"{base}{path}"
        response = self._authorized_get(url, params)
        if response.status_code == 401:
            # The token may have been revoked or rotated early: fetch a new one and try once more.
            self._service_tokens.pop(DIRECTORY_SCOPE, None)
            response = self._authorized_get(url, params)
        if response.status_code in passthrough:
            return response
        if response.status_code == 403:
            # Not a token problem, so no refetch: the token lacks the `directory` scope, or Weave doesn't
            # let this app use the directory. Only an admin fixing Weave's config helps.
            logger.error(
                "Weave's directory refused Krater (403): add the `directory` scope to the Krater app in "
                "Weave and check KRATER_WEAVE_CLIENT_ID/SECRET"
            )
            raise WeaveUnavailableError("Weave's directory refused Krater's token (403); check the app config")
        if response.status_code not in (200, 404):
            raise WeaveUnavailableError(f"Weave's directory returned {response.status_code} for {path}")
        return response

    def _authorized_get(self, url: str, params: dict[str, str] | None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._service_token(DIRECTORY_SCOPE)}"}
        try:
            return self._http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise WeaveUnavailableError(f"could not reach Weave's directory at {url}") from exc

    # -- The CLI's tokens ------------------------------------------------------------------------

    def cli_token_sub(self, token: str) -> str | None:
        """Check a CLI token with the token itself: Doorkeeper's `/oauth/token/info` names the app it was issued to,
        and `/oauth/userinfo` gives its `sub` and applies Weave's app-access rules. (A token can't introspect itself:
        Doorkeeper refuses that, per RFC 7662.)"""
        client_id = self._settings.weave_cli_client_id
        if not client_id or not token or len(token) > 4096:
            return None
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = self._cli_tokens.get(key)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]
        base = (self._settings.weave_api_base_url or self._settings.weave_issuer).rstrip("/")
        headers = {"Authorization": f"Bearer {token}"}
        try:
            info = self._http.get(f"{base}/oauth/token/info", headers=headers)
            if info.status_code in (401, 403):
                return None
            if info.status_code != 200:
                raise WeaveUnavailableError(f"Weave answered {info.status_code} to a token check")
            data = info.json()
            if not isinstance(data, dict) or (data.get("application") or {}).get("uid") != client_id:
                return None
            userinfo = self._http.get(f"{base}/oauth/userinfo", headers=headers)
            if userinfo.status_code in (401, 403):
                return None
            if userinfo.status_code != 200:
                raise WeaveUnavailableError(f"Weave answered {userinfo.status_code} to userinfo")
            sub = userinfo.json().get("sub")
        except httpx.HTTPError as exc:
            raise WeaveUnavailableError("could not reach Weave to check a CLI token") from exc
        except ValueError as exc:
            raise WeaveUnavailableError("Weave's token check wasn't JSON") from exc
        if not isinstance(sub, str) or not sub:
            return None
        expires_in = data.get("expires_in")
        ttl = CLI_TOKEN_CACHE_SECONDS
        if isinstance(expires_in, int | float) and expires_in >= 0:
            ttl = min(ttl, float(expires_in))
        if len(self._cli_tokens) >= CLI_TOKEN_CACHE_MAX:
            self._cli_tokens.clear()
        self._cli_tokens[key] = (sub, time.monotonic() + ttl)
        return sub

    # -- Monthly reports -------------------------------------------------------------------------

    def send_report(self, report: ReportEmail) -> ReportReceipt:
        body: dict = {
            "kind": report.kind,
            "reference": report.reference,
            "subject": report.subject,
            "blocks": report.blocks,
        }
        if report.sub is not None:
            body["sub"] = report.sub
        if report.to is not None:
            body["to"] = report.to
        if report.pdf is not None:
            body["pdf"] = {"name": report.pdf_name, "data": base64.b64encode(report.pdf).decode("ascii")}
        response = self._post_report(body)
        if response.status_code == 401:
            # The token may have been revoked or rotated early: fetch a new one and try once more.
            self._service_tokens.pop(REPORTS_SCOPE, None)
            response = self._post_report(body)
        if response.status_code == 422:
            raise WeaveReportRefused(_string(self._object(response).get("error_description")) or "Weave refused it")
        if response.status_code == 403:
            raise WeaveUnavailableError("Weave refused the reports token (403): allow the `reports` scope on the app")
        if response.status_code == 503 and "reports_off" in response.text:
            raise WeaveUnavailableError("Weave has no reply address for reports yet (REPORTS_REPLY_TO)")
        if response.status_code not in (200, 202):
            raise WeaveUnavailableError(f"Weave answered {response.status_code} to a monthly report")
        answer = self._object(response)
        return ReportReceipt(
            queued=_count(answer.get("queued")),
            sent=_count(answer.get("sent")),
            skipped=_string(answer.get("skipped")) or None,
        )

    def _post_report(self, body: dict) -> httpx.Response:
        base = (self._settings.weave_api_base_url or self._settings.weave_issuer).rstrip("/")
        headers = {"Authorization": f"Bearer {self._service_token(REPORTS_SCOPE)}"}
        try:
            return self._http.post(f"{base}/api/v1/monthly_reports", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise WeaveUnavailableError("could not reach Weave to send a monthly report") from exc

    # -- client_credentials tokens ---------------------------------------------------------------

    def quilt_token(self) -> str:
        """Krater's client_credentials access token for Quilt's patch API (scope `quilt`)."""
        return self._service_token(QUILT_SCOPE)

    def invalidate_quilt_token(self) -> None:
        """Forget the cached Quilt token, so the next `quilt_token` call fetches a new one."""
        self._service_tokens.pop(QUILT_SCOPE, None)

    def stash_token(self) -> str:
        """Krater's client_credentials access token for Stash's archive API (scope `stash`)."""
        return self._service_token(STASH_SCOPE)

    def invalidate_stash_token(self) -> None:
        """Forget the cached Stash token, so the next `stash_token` call fetches a new one."""
        self._service_tokens.pop(STASH_SCOPE, None)

    def _service_token(self, scope: str) -> str:
        """Krater's client_credentials access token for `scope`, cached until shortly before it expires."""
        cached = self._service_tokens.get(scope)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]

        token_url = f"{self._settings.weave_issuer.rstrip('/')}/oauth/token"
        try:
            response = self._http.post(
                token_url,
                data={"grant_type": "client_credentials", "scope": scope},
                auth=(self._settings.weave_client_id, self._settings.weave_client_secret),
            )
        except httpx.HTTPError as exc:
            raise WeaveUnavailableError("could not reach Weave's token endpoint") from exc
        if response.status_code != 200:
            if response.status_code in (400, 401, 403):
                # Usually `invalid_scope`: an admin hasn't allowed this scope on the Krater app in Weave.
                logger.error(
                    "Weave refused Krater a client_credentials token for scope %r (%s): allow the scope on "
                    "the Krater app in Weave and check KRATER_WEAVE_CLIENT_ID/SECRET",
                    scope,
                    response.status_code,
                )
            raise WeaveUnavailableError(f"Weave refused Krater's {scope} token: {response.status_code}")

        body = self._object(response)
        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise WeaveUnavailableError("Weave's token response had no access_token")
        expires_in = body.get("expires_in")
        lifetime = float(expires_in) if isinstance(expires_in, int | float) else DEFAULT_TOKEN_LIFETIME_SECONDS

        self._service_tokens[scope] = (token, time.monotonic() + max(lifetime - TOKEN_EXPIRY_MARGIN_SECONDS, 0.0))
        return token

    @staticmethod
    def _directory_json(response: httpx.Response) -> object:
        try:
            return response.json()
        except ValueError as exc:
            raise WeaveUnavailableError("Weave's directory returned malformed JSON") from exc

    def _parse_user(self, data: object) -> WeaveUser:
        if not isinstance(data, dict) or not isinstance(data.get("sub"), str):
            raise WeaveUnavailableError("Weave's directory returned a malformed user record")
        return WeaveUser(
            sub=data["sub"],
            name=_string(data.get("name")),
            email=_string(data.get("email")),
            email_verified=data.get("email_verified") is True,
            slack_id=_string(data.get("slack_id")) or None,
            slack_member=_optional_bool(data.get("slack_member")),
            roles=self._roles.krater_roles(
                roles=data.get("roles"), groups=data.get("groups"), patches=data.get("patches")
            ),
            # Fail closed: only an explicit `true` counts as active.
            active=data.get("active") is True,
            # Only a real boolean counts; a missing or malformed value is "Weave didn't say".
            minor=_optional_bool(data.get("minor")),
            guardian_verified=_optional_bool(data.get("guardian_verified")),
            demographics_answered=_optional_bool(data.get("demographics_answered")),
            us_resident=_optional_bool(data.get("us_resident")),
            verification_status=_string(data.get("verification_status")) or None,
            slack_required=_optional_bool(data.get("slack_required")),
            code_of_conduct_required=_optional_bool(data.get("code_of_conduct_required")),
        )


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _optional_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


__all__ = ["LiveWeaveClient"]
