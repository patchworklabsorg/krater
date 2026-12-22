"""`LiveSlackClient` against a stubbed `slack_sdk.WebClient`: how `invite_users` copes with
`conversations.invite`'s all-or-nothing behavior and its per-user failures, and what the directory calls
(`users.info`, `users.lookupByEmail`) return."""

from __future__ import annotations

import logging
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

import pytest
from slack_sdk.errors import SlackApiError, SlackRequestError

from krater.config import Settings
from krater.slack.errors import SlackChannelMissingError, SlackRequestFailedError, SlackUnavailableError
from krater.slack.live import LiveSlackClient
from tests.slack.fake_server import DROP, fake_slack_server


class _InviteWebClient:
    """Records `conversations_invite` calls and raises whatever the test sets up."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def conversations_invite(self, **kwargs: Any) -> dict:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"ok": True}


def _api_error(code: str, errors: list[dict] | None = None) -> SlackApiError:
    response: dict[str, Any] = {"ok": False, "error": code}
    if errors is not None:
        response["errors"] = errors
    return SlackApiError(message=code, response=response)


def _client(web_client: _InviteWebClient) -> LiveSlackClient:
    return LiveSlackClient(Settings(slack_bot_token="xoxb-test"), web_client=web_client)  # type: ignore[arg-type]


def test_invites_with_force_so_one_bad_invitee_cant_block_the_rest() -> None:
    web_client = _InviteWebClient()

    _client(web_client).invite_users("C1", ["U1", "U2"])

    assert web_client.calls == [{"channel": "C1", "users": ["U1", "U2"], "force": True}]


def test_does_nothing_for_an_empty_list() -> None:
    web_client = _InviteWebClient()

    _client(web_client).invite_users("C1", [])

    assert web_client.calls == []


def test_people_already_in_the_channel_are_fine() -> None:
    error = _api_error("already_in_channel", [{"user": "U1", "ok": False, "error": "already_in_channel"}])

    _client(_InviteWebClient(error)).invite_users("C1", ["U1", "U2"])


def test_a_single_invitee_already_in_the_channel_is_fine() -> None:
    _client(_InviteWebClient(_api_error("already_in_channel"))).invite_users("C1", ["U1"])


def test_guests_and_stale_ids_are_skipped_and_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _api_error(
        "cant_invite",
        [
            {"user": "U_GUEST", "ok": False, "error": "user_is_restricted"},
            {"user": "U_FULLGUEST", "ok": False, "error": "ura_max_channels"},
            {"user": "U_GONE", "ok": False, "error": "user_not_found"},
            {"user": "U_IN", "ok": False, "error": "already_in_channel"},
        ],
    )
    client = _client(_InviteWebClient(error))
    # Alembic's logging setup (run by the test session's migration) disables loggers that already exist.
    monkeypatch.setattr(logging.getLogger("krater.slack.live"), "disabled", False)

    with caplog.at_level(logging.WARNING, logger="krater.slack.live"):
        client.invite_users("C1", ["U_GUEST", "U_FULLGUEST", "U_GONE", "U_IN", "U_OK"])

    assert "U_GUEST" in caplog.text
    assert "U_GONE" in caplog.text
    assert "U_IN" not in caplog.text


@pytest.mark.parametrize("code", ["app_cannot_join_channel", "org_user_not_in_team", "invitee_cant_see_channel"])
def test_a_bot_or_an_outsider_slack_wont_add_is_skipped(code: str) -> None:
    errors = [
        {"user": "U_BOT", "ok": False, "error": code},
        {"user": "U_IN", "ok": False, "error": "already_in_channel"},
    ]

    _client(_InviteWebClient(_api_error(code, errors))).invite_users("C1", ["U_BOT", "U_IN", "U_OK"])
    _client(_InviteWebClient(_api_error(code))).invite_users("C1", ["U_BOT"])
    with pytest.raises(SlackRequestFailedError, match=code):  # one of the two, unnamed: maybe neither was invited
        _client(_InviteWebClient(_api_error(code))).invite_users("C1", ["U_BOT", "U_OK"])


def test_a_channel_level_failure_still_raises() -> None:
    error = _api_error("is_archived")

    with pytest.raises(SlackRequestFailedError, match="is_archived"):
        _client(_InviteWebClient(error)).invite_users("C1", ["U1", "U2"])


def test_a_per_user_failure_it_cant_explain_still_raises() -> None:
    error = _api_error(
        "no_permission",
        [
            {"user": "U1", "ok": False, "error": "already_in_channel"},
            {"user": "U2", "ok": False, "error": "no_permission"},
        ],
    )

    with pytest.raises(SlackRequestFailedError):
        _client(_InviteWebClient(error)).invite_users("C1", ["U1", "U2"])


def test_a_network_error_is_unavailable() -> None:
    with pytest.raises(SlackUnavailableError):
        _client(_InviteWebClient(SlackRequestError("boom"))).invite_users("C1", ["U1"])


class _DirectoryWebClient:
    """Answers `users_info` / `users_lookupByEmail` with a canned user, or raises `error`."""

    def __init__(self, user: dict | None = None, error: Exception | None = None) -> None:
        self.user = user
        self.error = error

    def users_info(self, **kwargs: Any) -> dict:
        if self.error is not None:
            raise self.error
        return {"ok": True, "user": self.user}


def test_get_user_info_reads_the_guest_flags() -> None:
    user = {"id": "U1", "deleted": False, "is_restricted": True, "is_ultra_restricted": False, "profile": {}}

    info = _client(_DirectoryWebClient(user)).get_user_info("U1")  # type: ignore[arg-type]

    assert info is not None
    assert info.is_restricted is True


def test_get_user_info_is_none_for_an_unknown_user() -> None:
    assert _client(_DirectoryWebClient(error=_api_error("user_not_found"))).get_user_info("U404") is None  # type: ignore[arg-type]


class _KickWebClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def conversations_kick(self, **kwargs: Any) -> dict:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"ok": True}


def test_remove_user_kicks_them_from_the_channel() -> None:
    web_client = _KickWebClient()

    _client(web_client).remove_user("C1", "U1")  # type: ignore[arg-type]

    assert web_client.calls == [{"channel": "C1", "user": "U1"}]


@pytest.mark.parametrize("code", ["not_in_channel", "user_not_found"])
def test_someone_already_out_of_the_channel_or_slack_is_fine(code: str) -> None:
    # `user_not_found` was seen on staging (2026-10-22) for a stored Slack id the workspace doesn't have.
    _client(_KickWebClient(_api_error(code))).remove_user("C1", "U1")  # type: ignore[arg-type]


def test_a_refused_kick_raises() -> None:
    with pytest.raises(SlackRequestFailedError):
        _client(_KickWebClient(_api_error("restricted_action"))).remove_user("C1", "U1")  # type: ignore[arg-type]


def test_a_channel_that_is_gone_has_its_own_error() -> None:
    with pytest.raises(SlackChannelMissingError):
        _client(_InviteWebClient(_api_error("channel_not_found"))).invite_users("C1", ["U1"])


class _TakenNamesWebClient:
    """A workspace where `taken` channel names exist but Krater's app can't see those channels."""

    def __init__(self, taken: set[str]) -> None:
        self.taken = taken

    def conversations_create(self, *, name: str, is_private: bool) -> dict:
        if name in self.taken:
            raise _api_error("name_taken")
        return {"channel": {"id": f"C-{name}"}}

    def conversations_list(self, **kwargs: Any) -> dict:
        return {"channels": []}


def test_a_name_held_by_a_channel_krater_cant_see_gets_a_number() -> None:
    client = _client(_TakenNamesWebClient({"ganymede-rover"}))  # type: ignore[arg-type]
    assert client.create_channel("ganymede-rover") == "C-ganymede-rover-2"


def test_a_name_taken_every_time_still_raises() -> None:
    client = _client(_TakenNamesWebClient({"rover", "rover-2", "rover-3"}))  # type: ignore[arg-type]
    with pytest.raises(SlackRequestFailedError, match="name_taken"):
        client.create_channel("rover")


# -- A message that must never arrive twice, through the real `slack_sdk` client -------------------------------------


@pytest.mark.parametrize(
    ("answer", "code", "refused"),
    [
        ((200, {"ok": False, "error": "user_not_found"}), "user_not_found", True),
        ((200, {"ok": False, "error": "token_revoked"}), "token_revoked", True),
        ((429, {"ok": False, "error": "ratelimited"}), "ratelimited", True),
        ((429, "slow down"), None, True),
        ((200, {"ok": False, "error": "internal_error"}), "internal_error", False),
        ((503, {"ok": False, "error": "service_unavailable"}), "service_unavailable", False),
        ((503, "<html>Service Unavailable</html>"), None, False),
        ((200, "<html>Sign in to the network</html>"), None, False),
    ],
)
def test_a_failed_post_says_whether_slack_clearly_refused_it(answer, code: str | None, refused: bool) -> None:
    with fake_slack_server() as server:
        server.answer = answer

        with pytest.raises(SlackRequestFailedError) as failed:
            server.client.post_message_once("U1", blocks=[], text="Hi")

        assert (failed.value.code, failed.value.refused) == (code, refused)
        assert str(failed.value).startswith(f"chat.postMessage failed: {code or 'Received a response'}")
        assert server.calls == ["U1"]


def test_a_dropped_connection_never_sends_it_again() -> None:
    with fake_slack_server() as server:
        server.answer = DROP

        with pytest.raises(SlackUnavailableError):
            server.client.post_message_once("U1", blocks=[], text="Hi")

        assert server.calls == ["U1"]


def test_a_post_that_works_returns_its_ts() -> None:
    with fake_slack_server() as server:
        assert server.client.post_message_once("U1", blocks=[], text="Hi") == "1.0"


@pytest.mark.parametrize(
    ("method", "call"),
    [
        ("conversations.create", lambda server: server.client.create_channel("rover")),
        ("conversations.list", lambda server: server.client._find_channel_by_name("rover")),
        ("conversations.invite", lambda server: server.client.invite_users("C1", ["U1"])),
        ("conversations.kick", lambda server: server.client.remove_user("C1", "U1")),
        ("conversations.archive", lambda server: server.client.archive_channel("C1")),
        ("chat.postMessage", lambda server: server.client.post_message("C1", blocks=[], text="Hi")),
        ("chat.postMessage", lambda server: server.client.post_message_once("C1", blocks=[], text="Hi")),
        ("chat.update", lambda server: server.client.update_message("C1", "1.0", blocks=[], text="Hi")),
        ("views.open", lambda server: server.client.open_view("trigger", {})),
        ("click", lambda server: server.client.post_ephemeral_via_response_url(f"{server.url}click", "Hi")),
        ("users.info", lambda server: server.client.get_user_info("U1")),
    ],
)
def test_a_dropped_connection_is_unavailable_for_every_method(method: str, call) -> None:
    """The SDK raises `urllib`'s own errors, which no caller catches."""
    with fake_slack_server() as server:
        server.answer = DROP

        with pytest.raises(SlackUnavailableError):
            call(server)

        assert set(server.methods) == {method}


def test_a_post_that_never_left_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name lookup that fails for a moment: Slack can't have the message, so another try can't double it."""
    tries = []

    def fails_once(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise URLError("[Errno -3] Temporary failure in name resolution")
        return urlopen(*args, **kwargs)

    monkeypatch.setattr("slack_sdk.web.base_client.urlopen", fails_once)
    with fake_slack_server() as server:
        assert server.client.post_message_once("U1", blocks=[], text="Hi") == "1.0"

        assert (len(tries), server.calls) == (2, ["U1"])
