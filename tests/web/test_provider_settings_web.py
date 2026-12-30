"""The Providers section of /admin/compute: each provider's stop switch, price multiplier and transfer cap."""

from __future__ import annotations

from fastapi.testclient import TestClient

from krater.models import ComputeProviderSettings
from krater.services import provider_settings
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token


def _form(page: str, **fields: str) -> dict[str, str]:
    return {"price_multiplier": "1", "transfer_cap": "", "reason": "r", **fields, "csrf_token": get_csrf_token(page)}


def test_an_admin_sees_each_provider(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute")

    assert page.status_code == 200
    assert 'id="provider-vast"' in page.text
    assert "Price multiplier" in page.text and "takes bids in its own dollars" in page.text


def test_an_admin_sets_a_providers_transfer_cap(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text

    response = client.post(
        "/admin/compute/providers/vast",
        data=_form(page, transfer_cap="35", reason="Vast hosts"),
        follow_redirects=False,
    )

    assert response.status_code == 303 and response.headers["location"] == "/admin/compute#provider-vast"
    assert provider_settings.get(db_session, "vast").transfer_cap_microusd_per_gb == 35_000

    client.post("/admin/compute/providers/vast", data=_form(page, transfer_cap="", reason="Back"))
    assert provider_settings.get(db_session, "vast").transfer_cap_microusd_per_gb is None


def test_a_bad_multiplier_shows_the_form_again(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text

    bad = client.post("/admin/compute/providers/vast", data=_form(page, price_multiplier="20"))
    assert bad.status_code == 422 and "from 0.01 to 10" in bad.text

    bids = client.post("/admin/compute/providers/vast", data=_form(page, price_multiplier="0.2"))
    assert bids.status_code == 422 and "takes bids in its own dollars" in bids.text
    assert 'value="0.2"' in bids.text  # what the admin typed stays in the box
    assert db_session.get(ComputeProviderSettings, "vast") is None


def test_an_admin_stops_and_restarts_one_provider(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text

    stopped = client.post(
        "/admin/compute/providers/vast/stop",
        data={"reason": "Odd charges", "mode": "regular", "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert stopped.status_code == 303
    assert provider_settings.get(db_session, "vast").paused_reason == "Odd charges"
    page = client.get("/admin/compute").text
    assert "Vast.ai is stopped" in page and "Turn Vast.ai back on" in page

    client.post("/admin/compute/providers/vast/start", data={"reason": "Fixed", "csrf_token": get_csrf_token(page)})
    assert not provider_settings.get(db_session, "vast").paused


def test_a_provider_is_one_line_until_it_needs_a_look(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    assert '<details class="provider-settings" id="provider-vast">' in page

    refused = client.post("/admin/compute/providers/vast", data=_form(page, price_multiplier="20"))
    assert 'id="provider-vast" open>' in refused.text and 'id="provider-lambda">' in refused.text

    client.post("/admin/compute/providers/vast/stop", data=_form(page, mode="regular", reason="Prices"))
    assert 'id="provider-vast" open>' in client.get("/admin/compute").text


def test_an_unknown_provider_is_not_found(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text

    for path in ("/admin/compute/providers/nope", "/admin/compute/providers/nope/stop"):
        assert client.post(path, data=_form(page)).status_code == 404


def test_only_admins_may(client: TestClient, login_as, create_project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    project = create_project(member)
    token = get_csrf_token(client.get(f"/projects/{project.id}").text)
    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        for path in (
            "/admin/compute/providers/vast",
            "/admin/compute/providers/vast/stop",
            "/admin/compute/providers/vast/start",
        ):
            data = {"price_multiplier": "1", "transfer_cap": "5", "reason": "r", "csrf_token": token}
            assert client.post(path, data=data).status_code == 403
    assert db_session.get(ComputeProviderSettings, "vast") is None


def test_a_free_provider_has_a_limit_on_jobs_at_once(client: TestClient, login_as, db_session, monkeypatch) -> None:
    from krater import providers
    from krater.providers.testing import register_fake_cloud

    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    register_fake_cloud(funding="free")
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    assert 'name="max_concurrent"' in page and page.count('name="max_concurrent"') == 1  # not on Vast's row

    saved = client.post(
        "/admin/compute/providers/cloud", data=_form(page, max_concurrent="4", reason="Ration"), follow_redirects=False
    )
    assert saved.status_code == 303
    assert provider_settings.get(db_session, "cloud").max_concurrent_per_project == 4

    bad = client.post("/admin/compute/providers/cloud", data=_form(page, max_concurrent="four"))
    assert bad.status_code == 422 and "whole number" in bad.text

    client.post("/admin/compute/providers/cloud", data=_form(page, max_concurrent="", reason="No limit"))
    assert provider_settings.get(db_session, "cloud").max_concurrent_per_project is None


def test_an_admin_turns_on_that_machines_pass_models_on(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    where = "/admin/compute/providers/partner"
    assert page.count('name="share_port"') == 1 and provider_settings.get(db_session, "partner").share_port is None
    client.post(where, data=_form(page, share_port="21099"))
    client.post(where, data=_form(page))  # a page from before this field
    assert provider_settings.get(db_session, "partner").share_port == 21099
    client.post(where, data=_form(page, share_copies="2"))
    assert provider_settings.get(db_session, "partner").share_copies == 2
    assert 'name="share_copies" value="2"' in client.get("/admin/compute").text
    bad = client.post(where, data=_form(page, share_copies="0"))
    assert bad.status_code == 422 and "from 1 to 64" in bad.text
    bad = client.post(where, data=_form(page, share_port="80"))
    assert bad.status_code == 422 and "from 1024 to 65535" in bad.text
    client.post(where, data=_form(page, share_port=""))
    assert provider_settings.get(db_session, "partner").share_port is None
    assert client.post("/admin/compute/providers/vast", data=_form(page, share_port="21099")).status_code == 422


def test_an_admin_shares_out_the_jobs_over_the_relays_servers(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    where = "/admin/compute/providers/partner"
    assert (
        page.count('name="relay_shares"') == 1 and 'name="relay_shares" value=""' in page
    )  # off, and partner compute's
    assert provider_settings.get(db_session, "partner").relay_shares is None

    client.post(where, data=_form(page, relay_shares="0, 100"))
    assert provider_settings.get(db_session, "partner").relay_shares == [0, 100]
    assert 'name="relay_shares" value="0, 100"' in client.get("/admin/compute").text
    client.post(where, data=_form(page))  # a page from before this field
    assert provider_settings.get(db_session, "partner").relay_shares == [0, 100]

    bad = client.post(where, data=_form(page, relay_shares="100"))
    assert bad.status_code == 422 and 'name="relay_shares" value="100"' in bad.text and "such as 70, 30" in bad.text
    refused = client.post("/admin/compute/providers/vast", data=_form(page, relay_shares="50, 50"))
    assert refused.status_code == 422

    client.post(where, data=_form(page, relay_shares=""))
    db_session.expire_all()
    assert db_session.get(ComputeProviderSettings, "partner").relay_shares is None


def test_an_admin_sets_when_a_silent_machine_is_told(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    page = client.get("/admin/compute").text
    where = "/admin/compute/providers/partner"
    assert page.count('name="silent_alert_minutes"') == 1
    assert provider_settings.silent_alert_minutes(db_session) == 15

    client.post(where, data=_form(page, silent_alert_minutes="45"))
    assert provider_settings.silent_alert_minutes(db_session) == 45
    client.post(where, data=_form(page))  # a page from before this field
    assert provider_settings.silent_alert_minutes(db_session) == 45
    assert "after 45 minutes the alerts channel" in client.get("/admin/compute/partner").text

    for wrong in ("9", "1441", "soon"):
        assert client.post(where, data=_form(page, silent_alert_minutes=wrong)).status_code == 422
    assert client.post("/admin/compute/providers/vast", data=_form(page, silent_alert_minutes="45")).status_code == 422
    login_as(MEMBER_SUB)
    assert client.post(where, data=_form(page, silent_alert_minutes="60")).status_code in (403, 404)
    assert provider_settings.silent_alert_minutes(db_session) == 45
    login_as(ADMIN_SUB)
    client.post(where, data=_form(client.get("/admin/compute").text, silent_alert_minutes=""))
    assert provider_settings.silent_alert_minutes(db_session) == 15
