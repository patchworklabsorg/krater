"""`/static`: browsers must check for a newer copy, so a deploy's scripts and styles reach them at once."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_static_files_are_revalidated(client: TestClient) -> None:
    response = client.get("/static/js/application-form.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert "setUpOpenSource" in response.text
