"""The Slack membership gate (`docs/SPEC.md` "Roles & authentication", "Slack membership gate").

Signing in through Weave doesn't guarantee Slack membership: Weave signup is open, and new users join
Slack as single-channel guests until they accept the code of conduct. Weave's `slack_member` answer
wins when Weave gives one. Otherwise Krater asks Slack about the `slack_id` Weave gave: the account must
exist and not be deleted, `is_restricted` (a multi-channel guest) or `is_ultra_restricted` (a single-channel
guest).
"""

from __future__ import annotations

from krater.models import User
from krater.slack.client import SlackClient


def is_full_slack_member(
    slack_client: SlackClient,
    user: User,
    *,
    weave_slack_member: bool | None = None,
    slack_id: str | None = None,
) -> bool:
    """Whether `user` is a full (non-guest, active) member of the Patchwork Labs Slack.

    `weave_slack_member` is Weave's `slack_member` answer from a fresh directory lookup
    (`Actor.slack_member`). When Weave gave one, it decides. Otherwise this resolves the Slack account
    (`slack_id` from the caller's own directory lookup, else the one stored on the user) and asks `users.info`: the
    account must exist and not be deleted, `is_restricted` or `is_ultra_restricted`. No Slack account
    means not a member. Slack errors propagate rather than being read as either answer.
    """
    if weave_slack_member is not None:
        return weave_slack_member
    slack_id = slack_id or user.slack_user_id
    if not slack_id:
        return False
    info = slack_client.get_user_info(slack_id)
    if info is None:
        return False
    return not (info.deleted or info.is_restricted or info.is_ultra_restricted)


__all__ = ["is_full_slack_member"]
