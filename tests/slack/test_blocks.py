"""Slack refuses a message with a text that is too long (`krater.slack.blocks`)."""

from __future__ import annotations

import pytest

from krater.config import Settings
from krater.slack.blocks import MAX_FIELD, MAX_TEXT, fit
from krater.slack.live import LiveSlackClient


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def test_texts_that_fit_stay_as_they_are() -> None:
    blocks = [
        _section("a" * MAX_TEXT),
        {"type": "section", "fields": [{"type": "mrkdwn", "text": "b" * MAX_FIELD}]},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": "c"}, {"type": "image", "image_url": "https://x"}]},
        {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Approve"}}]},
    ]
    assert fit(blocks) == blocks


@pytest.mark.parametrize("tail", ["b" * 50, "&amp;" * 20, "<https://krater.example/projects/1|the project page>" * 2])
def test_a_long_text_is_cut_and_never_in_the_middle_of_a_link_or_an_escape(tail: str) -> None:
    for start in range(MAX_TEXT - 60, MAX_TEXT):
        (block,) = fit([_section("a" * start + tail)])
        said = block["text"]["text"]
        assert len(said) <= MAX_TEXT
        if start + len(tail) > MAX_TEXT:
            assert said.endswith(" …")
            kept = said.removesuffix(" …").lstrip("a")
            assert kept.count("<") == kept.count(">") and kept.count("&") == kept.count(";")


def test_long_fields_and_contexts_are_cut() -> None:
    long = {"type": "mrkdwn", "text": "a" * 5000}
    section, context = fit([{"type": "section", "fields": [long]}, {"type": "context", "elements": [long]}])
    assert len(section["fields"][0]["text"]) == MAX_FIELD
    assert len(context["elements"][0]["text"]) == MAX_TEXT


def test_the_client_cuts_what_it_sends() -> None:
    class Web:
        def __init__(self) -> None:
            self.sent: list[list[dict]] = []

        def chat_postMessage(self, *, channel, blocks, text):  # noqa: N802 - slack_sdk's name
            self.sent.append(blocks)
            return {"ts": "1.0"}

        def chat_update(self, *, channel, ts, blocks, text):
            self.sent.append(blocks)

    web = Web()
    client = LiveSlackClient(Settings(slack_bot_token="xoxb-test"), web_client=web)  # type: ignore[arg-type]
    client.post_message("C1", blocks=[_section("a" * 4000)], text="a")
    client.update_message("C1", "1.0", blocks=[_section("a" * 4000)], text="a")
    assert [len(blocks[0]["text"]["text"]) for blocks in web.sent] == [MAX_TEXT, MAX_TEXT]
