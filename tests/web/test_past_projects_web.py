"""Projects from before Krater over HTTP: `/past-projects`, `/admin/gallery` and what the public gallery shows."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.models import PastProject, User
from krater.services import past_projects
from krater.storage import get_object_store
from krater.weave import StubWeaveClient
from tests.conftest import MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import PNG_SIGNATURE, actor_for

ADMIN_SUB = "PWLADMINONE"
FORM = {
    "title": "Ice drill",
    "summary": "A drill for Europa.",
    "write_up": "We **built** it.",
    "tags": "robotics, ice",
    "finished_on": "2026-05",
    "credit_subs": "PWLMEMBERONE",
    "credit_names": "Sam Past\nJo Before",
    "names_confirmed": "yes",
}


@pytest.fixture(autouse=True)
def told(monkeypatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        "krater.web.routers.past_projects.slack_past_project.defer", lambda kind, target_id: calls.append(kind)
    )
    return calls


def _post(client: TestClient, page: str, url: str, **data):
    token = get_csrf_token(client.get(page).text)
    return client.post(url, data={"csrf_token": token, **data}, follow_redirects=False)


@pytest.fixture
def entry(client, login_as) -> str:
    """The URL of an entry an admin just started; the admin is signed in."""
    login_as(ADMIN_SUB)
    created = _post(client, "/admin/gallery", "/past-projects", title="Ice drill")
    assert created.status_code == 303, created.text
    return created.headers["location"]


def test_an_admin_writes_previews_and_publishes_one(client, login_as, entry, told) -> None:
    past_id = entry.rsplit("/", 1)[1]
    preview = _post(client, entry, f"{entry}/preview", **FORM)
    assert "Preview, not published" in preview.text and "Sam Past" in preview.text and "May 2026" in preview.text
    assert client.get(f"/gallery/{past_id}").status_code == 404

    published = _post(client, entry, entry, **FORM, form_action="publish")

    assert published.headers["location"] == f"/gallery/{past_id}"
    assert told == []  # nobody to tell: the admin added it themselves
    client.cookies.clear()
    page = client.get(f"/gallery/{past_id}").text
    assert "<strong>built</strong>" in page and "Mia Member" in page and "Jo Before" in page
    assert "Compute spend" not in page and "May 2026" in page
    assert "PWLMEMBERONE" not in page
    listing = client.get("/gallery").text
    assert f'href="/gallery/{past_id}"' in listing and "A drill for Europa." in listing


def test_an_invited_member_submits_and_an_admin_publishes(client, login_as, told) -> None:
    login_as(MEMBER_SUB)
    assert "/past-projects" not in client.get("/").text
    assert "by invitation" in client.get("/past-projects").text
    assert _post(client, "/", "/past-projects", title="Ice drill").status_code == 403

    login_as(ADMIN_SUB)
    assert _post(client, "/admin/gallery", "/admin/gallery/invites", patchwork_id=MEMBER_SUB).status_code == 303
    assert "Mia Member" in client.get("/admin/gallery").text

    login_as(MEMBER_SUB)
    assert 'href="/past-projects"' in client.get("/").text
    entry = _post(client, "/past-projects", "/past-projects", title="Ice drill").headers["location"]
    refused = _post(client, entry, entry, title="Ice drill", form_action="submit")
    assert refused.status_code == 422 and "Not saved yet" in refused.text
    assert _post(client, entry, entry, **FORM, form_action="publish").status_code == 403
    assert _post(client, entry, entry, **FORM, form_action="submit").headers["location"] == entry
    assert "Take it back to change it" in client.get(entry).text

    login_as(ADMIN_SUB)
    assert "1 waiting for you" in client.get("/admin").text
    _post(client, entry, f"{entry}/send-back", note="Add a photo.")
    login_as(MEMBER_SUB)
    assert "Add a photo." in client.get(entry).text
    _post(client, entry, entry, **FORM, form_action="submit")
    login_as(ADMIN_SUB)
    assert _post(client, entry, entry, **FORM, form_action="publish").status_code == 303

    assert told == ["invited", "submitted", "sent_back", "submitted", "published"]


def test_a_refused_save_keeps_what_was_typed(client, entry) -> None:
    refused = _post(client, entry, entry, **{**FORM, "finished_on": "May", "demo_url": "nope"}, form_action="publish")

    assert refused.status_code == 422
    assert "Give the year and month" in refused.text and "Enter a full http" in refused.text
    assert "Jo Before" in refused.text and 'value="nope"' in refused.text


def test_strangers_get_nothing(client, login_as, entry) -> None:
    for sub in (OTHER_MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        assert client.get(entry).status_code == 404
        assert client.get(f"{entry}/preview").status_code == 404
        assert client.get("/admin/gallery").status_code == 403
        for action in ("", "/unpublish", "/delete", "/send-back", "/take-back", "/images/presign", "/images/confirm"):
            assert _post(client, "/", f"{entry}{action}", **FORM).status_code == 404, action
        for url in ("/admin/gallery/invites", f"/admin/gallery/invites/{uuid.uuid4()}/withdraw"):
            assert _post(client, "/", url, patchwork_id=sub).status_code == 403
    client.cookies.clear()
    assert client.get(entry, follow_redirects=False).status_code == 303


def test_images_upload_show_once_published_and_go_with_the_entry(client, login_as, entry, db_session: Session) -> None:
    store = get_object_store()
    past_id = entry.rsplit("/", 1)[1]
    images = {}
    for role in ("primary", "inline"):
        asked = _post(client, entry, f"{entry}/images/presign", content_type="image/png", role=role).json()
        assert asked["key"].startswith(f"gallery/{past_id}/")
        store.put(asked["key"], content_type="image/png", size_bytes=2048, content=PNG_SIGNATURE)
        images[role] = _post(client, entry, f"{entry}/images/confirm", key=asked["key"], role=role).json()
    path = images["inline"]["path"]
    write_up = {**FORM, "write_up": f"![The drill]({path})"}
    assert client.get(path, follow_redirects=False).status_code == 307  # the admin's own preview shows it
    client.cookies.clear()
    assert client.get(path, follow_redirects=False).status_code == 404

    # A member previews the images of the entry they added, and no one else's.
    login_as(MEMBER_SUB)
    assert client.get(path, follow_redirects=False).status_code == 404
    member = db_session.scalar(sa.select(User).where(User.weave_sub == MEMBER_SUB))
    db_session.execute(sa.update(PastProject).values(created_by_id=member.id))
    db_session.commit()
    assert client.get(path, follow_redirects=False).status_code == 307

    login_as(ADMIN_SUB)
    _post(client, entry, entry, **write_up, form_action="publish")
    client.cookies.clear()
    page = client.get(f"/gallery/{past_id}").text
    assert f'<img src="{path}" alt="The drill"' in page and 'class="gallery-hero"' in page
    assert client.get(path, follow_redirects=False).status_code == 307

    login_as(ADMIN_SUB)
    assert _post(client, entry, f"{entry}/delete").headers["location"] == "/admin/gallery"
    assert store.head(images["primary"]["key"]) is None and store.head(images["inline"]["key"]) is None
    assert client.get(f"/gallery/{past_id}").status_code == 404


def test_a_bad_upload_or_someone_elses_key_is_refused(client, entry) -> None:
    store = get_object_store()
    assert _post(client, entry, f"{entry}/images/presign", content_type="text/html").status_code == 422
    key = _post(client, entry, f"{entry}/images/presign", content_type="image/png").json()["key"]
    store.put(key, content_type="image/png", size_bytes=10, content=b"<html>")
    assert _post(client, entry, f"{entry}/images/confirm", key=key).status_code == 422
    assert store.head(key) is None
    assert _post(client, entry, f"{entry}/images/confirm", key="projects/x/y.png").status_code == 403


def test_the_entry_page_offers_only_what_applies(client, login_as, db_session: Session) -> None:
    admin = actor_for(login_as(ADMIN_SUB))
    past_projects.invite(db_session, admin, sub=MEMBER_SUB, weave_client=StubWeaveClient())
    past = past_projects.create(db_session, actor_for(login_as(MEMBER_SUB)), title="Ice drill")
    db_session.commit()

    page = client.get(f"/past-projects/{past.id}").text

    assert "Save and submit" in page and "Save and publish" not in page and "Send it back" not in page
