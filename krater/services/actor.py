"""Who is performing an action, and which Krater roles Weave says they hold.

Built by the web layer (or Slack handlers) from a fresh Weave directory lookup (see
`krater.services.users.authorize`), then passed explicitly into services. Services authorize against
`groups` here and never read `User.roles_cached`. The role names are Krater's own `ganymede:*` names;
`krater.weave.roles` translates Weave's role keys (or group slugs) into them, so review snapshots
(`Review.reviewer_groups`) and approval policies (`ApprovalPolicy.required_group`) read the same.
"""

from __future__ import annotations

from dataclasses import dataclass

from krater.models import User

GROUP_MEMBER = "ganymede:member"
GROUP_REVIEWER = "ganymede:reviewer"
GROUP_ADMIN = "ganymede:admin"


@dataclass(frozen=True)
class Actor:
    user: User
    groups: frozenset[str]
    # Weave's `slack_member` from the same lookup; `None` when Weave didn't say (or for an actor not
    # built from a fresh lookup). The Slack membership gate prefers it over asking Slack.
    slack_member: bool | None = None
    # Weave's `slack_required` and `code_of_conduct_required` from the same lookup (`None`: Weave didn't say). A
    # sponsored project's member needs no Slack; an exempt guest is told to ask a Slack admin, not to accept the code.
    slack_required: bool | None = None
    code_of_conduct_required: bool | None = None
    # Weave's `demographics_answered` from the same lookup (`None`: Weave didn't say). The submit checklist reads it;
    # the submit itself asks Weave again (`krater.services.demographics`).
    demographics_answered: bool | None = None
    # The name and email Weave gave in the same lookup. Kept only for this request: Krater stores no
    # member data (docs/weave-integration.md). Empty for an actor not built from a lookup.
    name: str = ""
    email: str | None = None

    @property
    def display_name(self) -> str:
        """The actor's name, else their Patchwork ID."""
        return self.name or self.user.weave_sub

    def in_group(self, group: str) -> bool:
        return group in self.groups

    @property
    def is_member(self) -> bool:
        return GROUP_MEMBER in self.groups

    @property
    def is_reviewer(self) -> bool:
        return GROUP_REVIEWER in self.groups

    @property
    def is_admin(self) -> bool:
        return GROUP_ADMIN in self.groups
