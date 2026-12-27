"""Shared fixtures for `tests/services`: quick user/actor factories, and a stub Weave that knows them."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from krater.models import Project, ProjectMember, User
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER, Actor
from krater.weave import RoleMapping, StubWeaveClient, WeaveUnavailableError

_counter = itertools.count()


#: Weave profile (name, email) per test user's sub. Krater stores none of these on `User`
#: (docs/weave-integration.md), so the factory keeps them here for `register_in_weave`.
PROFILES: dict[str, tuple[str, str]] = {}


class DownWeave:
    """A Weave that can't be reached."""

    def get_user(self, sub: str, *, fresh: bool = False):
        raise WeaveUnavailableError("down")


class SpyWeave:
    """Records the `fresh` flag of every directory lookup, then asks the real stub."""

    def __init__(self, inner: StubWeaveClient) -> None:
        self.inner = inner
        self.fresh_flags: list[bool] = []

    def get_user(self, sub: str, *, fresh: bool = False):
        self.fresh_flags.append(fresh)
        return self.inner.get_user(sub, fresh=fresh)


@pytest.fixture
def make_user(db_session: Session):
    """Factory: create and flush a `User` with a unique `weave_sub`. The name and email are what the stub Weave
    will say about them once registered (`make_actor` does that)."""

    def _make_user(
        *,
        display_name: str = "Test User",
        email: str | None = None,
        slack_user_id: str | None = None,
    ) -> User:
        n = next(_counter)
        user = User(weave_sub=f"PWLTEST{n:06d}", slack_user_id=slack_user_id)
        PROFILES[user.weave_sub] = (display_name, email or f"user{n}@example.com")
        db_session.add(user)
        db_session.flush()
        return user

    return _make_user


@pytest.fixture
def weave(tmp_path) -> StubWeaveClient:
    """An empty stub Weave for this test. `make_actor` registers every actor in it, with their roles as
    Weave role keys, so anything that asks Weave (Slack clicks, reviewer invites) sees the same roles."""
    empty = tmp_path / "no_users.json"
    empty.write_text("[]")
    return StubWeaveClient(empty)


def register_in_weave(weave: StubWeaveClient, user: User, groups: frozenset[str]) -> None:
    """Add `user` to the stub Weave holding the Krater roles `groups`. Roles with no Weave key (such as
    a reviewer tier) are left out."""
    mapping = RoleMapping.default()
    name, email = PROFILES.get(user.weave_sub, ("Test User", f"{user.weave_sub}@example.com"))
    weave.put_user(
        user.weave_sub,
        name=name,
        email=email,
        roles=[mapping.weave_role_key(role) for role in sorted(groups) if role in mapping.role_keys],
    )


@pytest.fixture
def make_actor(db_session: Session, make_user, weave: StubWeaveClient):
    """Factory: build an `Actor` with the given groups, backed by a fresh (or supplied) `User`. The
    groups are also cached on the user and registered in the `weave` stub."""

    def _make_actor(*, groups: frozenset[str] = frozenset(), user: User | None = None, **user_kwargs) -> Actor:
        user = user or make_user(**user_kwargs)
        user.roles_cached = sorted(groups)
        db_session.flush()
        register_in_weave(weave, user, groups)
        name, email = PROFILES.get(user.weave_sub, ("Test User", None))
        return Actor(user=user, groups=groups, name=name, email=email)

    return _make_actor


@pytest.fixture
def member(make_actor) -> Actor:
    """A plain Ganymede member: can submit, but not review or admin-override."""
    return make_actor(groups=frozenset({GROUP_MEMBER}))


@pytest.fixture
def reviewer(make_actor) -> Actor:
    """A Ganymede reviewer (and member)."""
    return make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))


@pytest.fixture
def admin(make_actor) -> Actor:
    """A Ganymede admin (and member)."""
    return make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))


def add_to_team(db_session: Session, project: Project, actor: Actor, *, accepted: bool = True) -> ProjectMember:
    """Put `actor` on `project`'s team directly (accepted, or just invited), skipping the Weave lookup."""
    member = ProjectMember(
        project_id=project.id,
        user_id=actor.user.id,
        invited_by_id=project.submitter_id,
        accepted_at=datetime.now(UTC) if accepted else None,
    )
    project.members.append(member)
    db_session.flush()
    return member
