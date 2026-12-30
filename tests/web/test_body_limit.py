"""Krater reads at most `MAX_BODY_BYTES` of a request, whoever sends it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from krater.web.body_limit import MAX_BODY_BYTES
from tests.conftest import MEMBER_SUB, get_csrf_token

BIG = MAX_BODY_BYTES + 1


@pytest.mark.parametrize(
    "path", ["/runner/v1/heartbeat", "/partner/v1/poll", "/partner/v1/token", "/slack/interactions"]
)
def test_a_huge_body_is_refused_before_anyone_is_checked(client: TestClient, path: str) -> None:
    assert client.post(path, content=b"x" * BIG).status_code == 413


def test_a_body_that_hides_its_size_is_cut_off_too(client: TestClient) -> None:
    sent = 0

    def chunks():
        nonlocal sent
        for _ in range(1000):
            sent += 1
            yield b"x" * 65536

    assert client.post("/runner/v1/heartbeat", content=chunks()).status_code == 413


def test_a_huge_form_shows_a_page_that_says_why(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    token = get_csrf_token(client.get("/projects/new").text)

    response = client.post(
        "/projects/new", data={"csrf_token": token, "write_up": "x" * BIG}, headers={"accept": "text/html"}
    )

    assert response.status_code == 413
    assert "too much to send at once" in response.text and "<html" in response.text


def test_a_big_but_real_request_still_goes_through(client: TestClient) -> None:
    names = [f"{n:04d}" + "x" * 508 for n in range(1000)]

    assert client.post("/runner/v1/files/workspace/delete", json={"names": names}).status_code == 403  # no token
