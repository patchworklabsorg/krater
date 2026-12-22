"""`StubWeaveClient`: a fake Weave for `KRATER_WEAVE_MODE=stub` (development and tests).

Makes no network calls. Users come from a JSON fixture (`weave_stub_users_file`, or the bundled
`stub_users.json` when that setting is blank). `authorization_url` points at the local `/auth/stub`
picker page; `exchange_code` treats the authorization code as the chosen user's `sub` directly.

Each fixture user has the same fields a real Weave sends: `sub`, `name`, `email`, `email_verified`,
`slack_id`, optional `slack_member`, `groups` (group slugs), `roles` (Weave app role keys; leave it out
to exercise the group-slug fallback), optional `patches` (patch slug -> patch role keys; leave it out for a
token without the `patches` scope), and optional `minor`, `guardian_verified`, `demographics_answered`,
`us_resident` and `verification_status` (leave them out for "Weave didn't say").
Sign-in and the directory lookups translate them with the same `RoleMapping` the live client uses.
Tests change a user mid-test with `set_roles` (also for `patches`), `set_active`, `set_minor`, `set_guardian_verified`,
`set_demographics_answered`, `set_verification_status` or `remove_user`. The app
refuses stub mode in production.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from krater.weave.errors import WeaveAuthError
from krater.weave.roles import RoleMapping
from krater.weave.types import ReportEmail, ReportReceipt, WeaveIdentity, WeaveUser

#: The fake client_credentials token `quilt_token` returns. A real Quilt refuses it (Weave never issued it).
STUB_QUILT_TOKEN = "stub-quilt-token"
#: The fake client_credentials token `stash_token` returns. A real Stash refuses it too.
STUB_STASH_TOKEN = "stub-stash-token"
#: The stub accepts `<prefix>:<sub>` as a Krater CLI token for that fixture user.
STUB_CLI_TOKEN_PREFIX = "stub-cli-token"

#: `set_roles` leaves `patches` as it is unless the test passes it.
_KEEP = object()

#: The bundled fixture, used whenever `settings.weave_stub_users_file` is blank.
DEFAULT_STUB_USERS_FILE = Path(__file__).parent / "stub_users.json"


@dataclass(frozen=True)
class StubUser:
    """One fixture user, as Weave would describe them (role keys and group slugs, not Krater names)."""

    sub: str
    name: str
    email: str
    email_verified: bool
    slack_id: str | None
    slack_member: bool | None
    groups: tuple[str, ...]
    roles: tuple[str, ...] | None  # None: Weave sends no `roles` field
    active: bool
    # Patch slug -> patch role keys, kept as Weave would send it (a malformed value stays malformed).
    # None: Weave sends no `patches` field.
    patches: object = None
    minor: bool | None = None  # None: Weave sends no `minor` field
    guardian_verified: bool | None = None  # None: Weave sends no `guardian_verified` field
    demographics_answered: bool | None = None  # None: Weave sends no `demographics_answered` field
    us_resident: bool | None = None  # None: no standing US residency result, or no `us_resident` field
    verification_status: str | None = None  # None: Weave sends no `verification_status` field
    slack_required: bool | None = None  # None: Weave sends no `slack_required` field
    code_of_conduct_required: bool | None = None  # None: Weave sends no `code_of_conduct_required` field


class StubWeaveClient:
    """A `WeaveClient` backed by a local JSON fixture of fake users. See the module docstring for the
    fixture's shape."""

    def __init__(self, stub_users_file: str | Path | None = None, *, role_mapping: RoleMapping | None = None) -> None:
        path = Path(stub_users_file) if stub_users_file else DEFAULT_STUB_USERS_FILE
        raw_users = json.loads(path.read_text())
        self._mapping = role_mapping if role_mapping is not None else RoleMapping.default()

        self._users_by_sub: dict[str, StubUser] = {}
        # How often `quilt_token` / `invalidate_quilt_token` were called, for tests.
        self.quilt_token_requests = 0
        self.quilt_token_invalidations = 0
        self.stash_token_requests = 0
        self.stash_token_invalidations = 0
        # Every monthly report `send_report` was asked for, and what it answers for a (kind, sub or address): a receipt,
        # or an error to raise. Without one it answers as Weave does for an adult with nothing special about them.
        self.reports: list[ReportEmail] = []
        self.report_answers: dict[tuple[str, str], ReportReceipt | Exception] = {}
        for entry in raw_users:
            raw_roles = entry.get("roles")
            user = StubUser(
                sub=entry["sub"],
                name=entry["name"],
                email=entry["email"],
                email_verified=entry.get("email_verified", True),
                slack_id=entry.get("slack_id"),
                slack_member=entry.get("slack_member"),
                groups=tuple(entry.get("groups", [])),
                roles=None if raw_roles is None else tuple(raw_roles),
                active=entry.get("active", True),
                patches=entry.get("patches"),
                minor=entry.get("minor"),
                guardian_verified=entry.get("guardian_verified"),
                demographics_answered=entry.get("demographics_answered"),
                us_resident=entry.get("us_resident"),
                verification_status=entry.get("verification_status"),
                slack_required=entry.get("slack_required"),
                code_of_conduct_required=entry.get("code_of_conduct_required"),
            )
            self._users_by_sub[user.sub] = user

    # -- WeaveClient protocol ------------------------------------------------------------------------

    def authorization_url(self, *, state: str, nonce: str, code_verifier: str, redirect_uri: str) -> str:
        del code_verifier  # no real PKCE exchange happens in stub mode
        params = urlencode({"state": state, "nonce": nonce, "redirect_uri": redirect_uri})
        return f"/auth/stub?{params}"

    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str, nonce: str) -> WeaveIdentity:
        del code_verifier, redirect_uri, nonce  # the stub trusts the code (a fixture `sub`) directly
        user = self._users_by_sub.get(code)
        if user is None:
            raise WeaveAuthError(f"no stub user with sub {code!r}")
        record = self._record(user)
        return WeaveIdentity(
            sub=record.sub,
            name=record.name,
            email=record.email,
            email_verified=record.email_verified,
            slack_id=record.slack_id,
            slack_member=record.slack_member,
            roles=record.roles,
        )

    def get_user(self, sub: str, *, fresh: bool = False) -> WeaveUser | None:
        user = self._users_by_sub.get(sub)
        return None if user is None else self._record(user)

    def list_users_with_role(self, role: str) -> list[WeaveUser]:
        # The union of the app-role list and the patch-role list, as the live client asks Weave for both.
        records = (self._record(user) for user in self._users_by_sub.values())
        return [record for record in records if role in record.roles]

    def quilt_token(self) -> str:
        self.quilt_token_requests += 1
        return STUB_QUILT_TOKEN

    def invalidate_quilt_token(self) -> None:
        self.quilt_token_invalidations += 1

    def stash_token(self) -> str:
        self.stash_token_requests += 1
        return STUB_STASH_TOKEN

    def invalidate_stash_token(self) -> None:
        self.stash_token_invalidations += 1

    def cli_token_sub(self, token: str) -> str | None:
        prefix = f"{STUB_CLI_TOKEN_PREFIX}:"
        if not token.startswith(prefix):
            return None
        sub = token[len(prefix) :]
        user = self._users_by_sub.get(sub)
        return sub if user is not None and user.active else None

    def send_report(self, report: ReportEmail) -> ReportReceipt:
        self.reports.append(report)
        reader = report.to or report.sub or ""
        answer = self.report_answers.get((report.kind, reader))
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        if report.kind != "partner" and reader not in self._users_by_sub:
            return ReportReceipt(skipped="no_recipients")
        return ReportReceipt(queued=1)

    # -- Stub-only helpers ---------------------------------------------------------------------------

    @staticmethod
    def cli_token_for(sub: str) -> str:
        """A CLI access token the stub accepts for `sub` (tests and local dev)."""
        return f"{STUB_CLI_TOKEN_PREFIX}:{sub}"

    def list_all_users(self) -> list[WeaveUser]:
        """Every fixture user, in file order, with Krater role names. Used by the `/auth/stub` picker."""
        return [self._record(user) for user in self._users_by_sub.values()]

    def put_user(
        self,
        sub: str,
        *,
        name: str = "",
        email: str = "",
        email_verified: bool = True,
        slack_id: str | None = None,
        slack_member: bool | None = None,
        roles: Iterable[str] | None = (),
        groups: Iterable[str] = (),
        active: bool = True,
        patches: object = None,
        minor: bool | None = None,
        guardian_verified: bool | None = None,
        demographics_answered: bool | None = None,
        us_resident: bool | None = None,
        verification_status: str | None = "verified",
        slack_required: bool | None = None,
        code_of_conduct_required: bool | None = None,
    ) -> None:
        """Add or replace a user. `roles` are Weave app role keys (`None` for no `roles` field at all),
        `groups` are group slugs, `patches` maps a patch slug to patch role keys (`None` for no `patches` field),
        and `minor`, `guardian_verified`, `demographics_answered` or
        `verification_status` is `None` when Weave sends no such field. A put user has passed ID verification
        unless the test says otherwise."""
        self._users_by_sub[sub] = StubUser(
            sub=sub,
            name=name,
            email=email,
            email_verified=email_verified,
            slack_id=slack_id,
            slack_member=slack_member,
            groups=tuple(groups),
            roles=None if roles is None else tuple(roles),
            active=active,
            patches=_copy_patches(patches),
            minor=minor,
            guardian_verified=guardian_verified,
            demographics_answered=demographics_answered,
            us_resident=us_resident,
            verification_status=verification_status,
            slack_required=slack_required,
            code_of_conduct_required=code_of_conduct_required,
        )

    def set_roles(
        self,
        sub: str,
        roles: Iterable[str] | None,
        *,
        groups: Iterable[str] | None = None,
        patches: object = _KEEP,
    ) -> None:
        """Change what Weave says `sub` holds: Weave app role keys (`None` for no `roles` field at all) and,
        optionally, group slugs and the `patches` value (`None` for no `patches` field). For tests that revoke
        or grant a role mid-test. Krater holds the union of app and patch roles, so revoking a role a user holds
        both ways takes both."""
        user = self._users_by_sub[sub]
        changes: dict = {"roles": None if roles is None else tuple(roles)}
        if groups is not None:
            changes["groups"] = tuple(groups)
        if patches is not _KEEP:
            changes["patches"] = _copy_patches(patches)
        self._users_by_sub[sub] = dataclasses.replace(user, **changes)

    def set_active(self, sub: str, active: bool) -> None:
        """Lock (`False`) or unlock a user, as a Weave admin would."""
        self._users_by_sub[sub] = dataclasses.replace(self._users_by_sub[sub], active=active)

    def set_minor(self, sub: str, minor: bool | None) -> None:
        """Change what Weave says about `sub`'s age: `True` (under 18), `False`, or `None` (no field)."""
        self._users_by_sub[sub] = dataclasses.replace(self._users_by_sub[sub], minor=minor)

    def set_guardian_verified(self, sub: str, verified: bool | None) -> None:
        """Change whether Weave says a Weave admin verified `sub`'s guardian (`None`: no field)."""
        self._users_by_sub[sub] = dataclasses.replace(self._users_by_sub[sub], guardian_verified=verified)

    def set_demographics_answered(self, sub: str, answered: bool | None) -> None:
        """Change whether Weave says `sub` saved an answer to the demographics form (`None`: no field)."""
        self._users_by_sub[sub] = dataclasses.replace(self._users_by_sub[sub], demographics_answered=answered)

    def set_us_resident(self, sub: str, resident: bool | None) -> None:
        """Change Weave's US residency result for `sub` (`None`: no standing result)."""
        self._users_by_sub[sub] = dataclasses.replace(self._users_by_sub[sub], us_resident=resident)

    def set_verification_status(self, sub: str, status: str | None) -> None:
        """Change Weave's identity verification status for `sub` (`None`: no field)."""
        self._users_by_sub[sub] = dataclasses.replace(self._users_by_sub[sub], verification_status=status)

    def set_onboarding(self, sub: str, *, slack_required: bool | None, code_of_conduct_required: bool | None) -> None:
        """Change whether Weave says Slack and the code of conduct apply to `sub` (`None`: no field)."""
        self._users_by_sub[sub] = dataclasses.replace(
            self._users_by_sub[sub], slack_required=slack_required, code_of_conduct_required=code_of_conduct_required
        )

    def remove_user(self, sub: str) -> None:
        """Make the directory answer 404 for `sub`, as Weave does for a user Krater may not see."""
        self._users_by_sub.pop(sub, None)

    def _record(self, user: StubUser) -> WeaveUser:
        return WeaveUser(
            sub=user.sub,
            name=user.name,
            email=user.email,
            email_verified=user.email_verified,
            slack_id=user.slack_id,
            slack_member=user.slack_member,
            roles=self._mapping.krater_roles(roles=user.roles, groups=user.groups, patches=user.patches),
            active=user.active,
            minor=user.minor,
            guardian_verified=user.guardian_verified,
            demographics_answered=user.demographics_answered,
            us_resident=user.us_resident,
            verification_status=user.verification_status,
            slack_required=user.slack_required,
            code_of_conduct_required=user.code_of_conduct_required,
        )


def _copy_patches(patches: object) -> object:
    """A copy of a `patches` value, so a test changing its own dict later doesn't change the stub. A malformed
    value is kept as it is, for tests of the fail-closed rule."""
    if isinstance(patches, Mapping):
        return {slug: list(keys) if isinstance(keys, list | tuple) else keys for slug, keys in patches.items()}
    return patches


__all__ = ["DEFAULT_STUB_USERS_FILE", "STUB_QUILT_TOKEN", "StubUser", "StubWeaveClient"]
