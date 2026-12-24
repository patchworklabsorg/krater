"""Choosing a job's provider on the job form and in the API, "Run again" keeping it, and the admin's list of providers
a project may use."""

from __future__ import annotations

import dataclasses
import html
import json
import re

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.config import get_settings
from krater.models import ComputeJob
from krater.services import provider_settings
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_api import JOB, _as
from tests.web.test_compute_pages import FORM, _job


@pytest.fixture(autouse=True)
def vast_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def two(monkeypatch) -> None:
    vast = providers.registered()["vast"]
    monkeypatch.setitem(providers._REGISTRY, "cloud", dataclasses.replace(vast, name="cloud", title="Test Cloud"))
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    return approved_project(member, reviewer)


def _jobs(db_session, project) -> list[ComputeJob]:
    return list(db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)))


def test_with_one_provider_the_form_has_no_choice(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "Where it runs" not in page and 'name="provider"' not in page


def test_with_two_the_form_offers_them(client: TestClient, login_as, project, db_session, two) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "Where it runs" in page
    assert 'value="vast" checked' in page and 'value="cloud"' in page

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "provider": "cloud", "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert [job.provider for job in _jobs(db_session, project)] == ["cloud"]


def test_the_form_leaves_out_a_provider_the_project_may_not_use(
    client: TestClient, login_as, project, db_session, two
) -> None:
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Vast only")
    db_session.flush()
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "Test Cloud" not in page and "Where it runs" not in page

    refused = client.post(
        f"/projects/{project.id}/compute", data={**FORM, "provider": "cloud", "csrf_token": get_csrf_token(page)}
    )
    assert refused.status_code == 422 and _jobs(db_session, project) == []


def test_run_again_keeps_the_provider(client: TestClient, login_as, project, db_session, two) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member, provider="cloud")
    form = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert 'value="cloud" checked' in form

    spec = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()
    assert spec["provider"] == "cloud" and spec["spec"]["provider"] == "cloud"


def _shapes(page: str) -> dict:
    return json.loads(html.unescape(re.search(r'data-providers="([^"]*)"', page).group(1)))


def test_run_again_on_a_lost_provider_asks_where_and_never_picks_another(
    client: TestClient, login_as, project, db_session, two
) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member, provider="cloud")
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Vast only")
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert "ran on Test Cloud, which this project can" in page
    assert 'value="vast" checked' not in page and '<input type="hidden" name="provider" value="cloud">' in page

    refused = client.post(
        f"/projects/{project.id}/compute", data={**FORM, "provider": "cloud", "csrf_token": get_csrf_token(page)}
    )
    assert refused.status_code == 422 and len(_jobs(db_session, project)) == 1
    chosen = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "provider": ["cloud", "vast"], "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert chosen.status_code == 303
    assert {each.provider for each in _jobs(db_session, project)} == {"cloud", "vast"}


def test_a_project_that_may_run_nowhere_is_told_so(client: TestClient, login_as, project, db_session, two) -> None:
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, [], reason="Paused")
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "nowhere to run jobs yet" in page and _shapes(page) == {}
    refused = client.post(f"/projects/{project.id}/compute", data={**FORM, "csrf_token": get_csrf_token(page)})
    assert refused.status_code == 422
    for shown in (page, refused.text):
        assert "Vast.ai" not in shown and "Test Cloud" not in shown


@pytest.fixture
def partner(monkeypatch, login_as, project, db_session) -> None:
    """A project that may use partner compute alone, on a Krater that builds SIFs from images."""
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda", "partner"])
    info = providers.registered()["partner"]
    monkeypatch.setitem(providers._REGISTRY, "partner", dataclasses.replace(info, runs_sif=False))
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["partner"], reason="Pilot")


#: What a browser sends for partner compute: the script leaves the fields out that don't count there.
PARTNER_FORM = {k: v for k, v in FORM.items() if k not in ("target", "max", "interruptible")} | {"gpu": "RTX 3090"}


def test_the_form_for_partner_compute_alone(
    client: TestClient, login_as, project, db_session, partner, compute_kicks
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "Where it runs" not in page and "Lambda" not in page and "starter job" not in page
    shape = _shapes(page)["partner"]
    assert shape["fixed"] and shape["rate"] == 150_000 and shape["longest"] == 30 * 24 * 60
    assert not {"boxes", "bids", "price", "rental-choice"} & set(shape["has"])

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**PARTNER_FORM, "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    [job] = _jobs(db_session, project)
    assert (job.provider, job.max_microusd, job.interruptible) == ("partner", 150_000, True)
    shown = client.get(response.headers["location"]).text
    assert "a fixed price with nothing else to pay" in shown and "billed per GB" not in shown
    assert compute_kicks == ["compute"]  # it doesn't wait for the scheduler's next minute


def test_the_whole_form_works_for_partner_compute_without_its_script(
    client: TestClient, login_as, project, db_session, partner
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    everything = {**FORM, "gpu": "RTX 3090", "order": "limit", "limit": "", "data_in_gb": "900"}
    response = client.post(
        f"/projects/{project.id}/compute",
        data={**everything, "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert response.status_code == 303 and _jobs(db_session, project)[0].data_in_gb is None


def test_the_estimate_for_partner_compute_is_the_fixed_price(client: TestClient, login_as, project, partner) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    shown = client.post(
        f"/projects/{project.id}/compute",
        data={**PARTNER_FORM, "action": "estimate", "csrf_token": get_csrf_token(page)},
    ).text
    assert "Up to $1.20 if it runs its full 8 hours, at the fixed price of $0.15 an hour" in shown


def test_lambda_rents_on_demand_whatever_the_form_says(client: TestClient, login_as, project, db_session, partner):
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["lambda"], reason="Lambda")
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    data = {k: v for k, v in FORM.items() if k not in ("target", "max")}
    data |= {"gpu": "A100 SXM4", "num_gpus": "8", "disk_gb": "64", "limit": "4.50", "csrf_token": get_csrf_token(page)}
    response = client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)
    assert response.status_code == 303, re.findall(r'field-error">([^<]*)', response.text)
    [job] = _jobs(db_session, project)
    assert job.interruptible is False and job.max_microusd == 4_500_000
    listed = client.get(f"/projects/{project.id}/compute").text
    assert listed.count("$4.5000/h") == 1  # one price, not "$4.5000/h / $4.5000/h"


@pytest.fixture
def azure(monkeypatch, login_as, project, db_session) -> None:
    """A project that may use Azure alone, where every machine is CPU only."""
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "azure"])
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["azure"], reason="CPU jobs")


@pytest.mark.parametrize("sent", [{"machine": "cpu"}, {"machine": "gpu", "order": "limit"}])  # with its script, without
def test_the_form_for_azure_is_cpu_only_and_takes_one_price(
    client: TestClient, login_as, project, db_session, azure, sent
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    shape = _shapes(page)["azure"]
    assert {"cpu", "image", "price", "rental-choice", "on-demand"} <= set(shape["has"])
    assert not {"gpu", "bids", "boxes", "cluster", "own-software"} & set(shape["has"])
    assert shape["gpus"] == [] and shape["most_machines"] == 1 and not shape["fixed"]
    assert '<label data-needs="gpu"><input type="radio" name="machine" value="gpu"' in page

    data = {k: v for k, v in FORM.items() if k not in ("target", "max", "gpu")}
    data |= {"cpu_cores": "8", "limit": "0.12", "csrf_token": get_csrf_token(page), **sent}
    response = client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)
    assert response.status_code == 303, re.findall(r'field-error">([^<]*)', response.text)
    [job] = _jobs(db_session, project)
    assert (job.provider, job.num_gpus, job.gpu_names, job.cpu_cores) == ("azure", 0, [], 8)
    # Interruptible at one price, but Azure has no bids: there is nothing to hold.
    assert (job.interruptible, job.max_microusd, job.on_outbid.value) == (True, 120_000, "move")

    again = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert 'value="0.12"' in again.split('id="job-limit"')[1].split(">")[0]


@pytest.mark.parametrize(("limit", "said"), [("900", "hourly cap"), ("", "price")])
def test_a_refused_price_for_azure_shows_on_the_one_price_field(
    client: TestClient, login_as, project, db_session, azure, limit, said
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    data = {k: v for k, v in FORM.items() if k != "gpu"}  # the hidden target and max are sent as well
    data |= {"machine": "cpu", "cpu_cores": "8", "limit": limit, "csrf_token": get_csrf_token(page)}
    refused = client.post(f"/projects/{project.id}/compute", data=data)
    assert refused.status_code == 422 and _jobs(db_session, project) == []
    shown = refused.text.split('id="job-limit"')[1].split("</div>")[0]
    assert "field-error" in shown and said in shown


def test_the_api_takes_a_limit_for_azure_and_needs_no_gpu(client: TestClient, project, db_session, azure) -> None:
    body = {k: v for k, v in JOB.items() if k not in ("gpu_names", "target_usd_per_hour", "max_usd_per_hour")}
    body |= {"limit_usd_per_hour": "0.12", "num_gpus": 0, "cpu_cores": 8}
    url = f"/api/v1/projects/{project.id}/jobs"
    queued = client.post(url, json=body, headers=_as(MEMBER_SUB))
    assert queued.status_code == 201, queued.text
    [job] = _jobs(db_session, project)
    assert (job.provider, job.on_outbid.value, job.max_microusd) == ("azure", "move", 120_000)

    asked = client.post(url, json={**body, "on_outbid": "hold"}, headers=_as(MEMBER_SUB))
    assert asked.status_code == 422 and set(asked.json()["fields"]) == {"on_outbid"}
    gpu = client.post(url, json={**body, "num_gpus": 1}, headers=_as(MEMBER_SUB))
    assert gpu.status_code == 422 and set(gpu.json()["fields"]) == {"num_gpus"}


def test_the_api_lists_the_projects_providers_and_needs_no_price_for_a_fixed_one(
    client: TestClient, login_as, project, db_session, partner, compute_kicks
) -> None:
    listed = client.get(f"/api/v1/projects/{project.id}/providers", headers=_as(MEMBER_SUB)).json()
    assert listed == {
        "providers": [
            {
                "name": "partner",
                "title": "Partner compute",
                "machine_usd_per_hour": "0.1500",
                "max_runtime_minutes": 43_200,
                "max_machines": 1,
            }
        ]
    }
    assert client.get(f"/api/v1/projects/{project.id}/providers", headers=_as(REVIEWER_SUB)).status_code == 403

    body = {k: v for k, v in JOB.items() if not k.endswith("_usd_per_hour")} | {"gpu_names": ["RTX 3090"]}
    estimate = client.post(f"/api/v1/projects/{project.id}/jobs/estimate", json=body, headers=_as(MEMBER_SUB))
    assert estimate.status_code == 200 and "$0.15 an hour" in estimate.json()["summary"]
    queued = client.post(f"/api/v1/projects/{project.id}/jobs", json=body, headers=_as(MEMBER_SUB))
    assert queued.status_code == 201, queued.text
    assert queued.json()["max_usd_per_hour"] == "0.1500"
    assert compute_kicks == ["compute"]

    # Run again after the price went up: the member never chose one, so the job takes the new one.
    provider_settings.update(
        db_session,
        actor_for(login_as(ADMIN_SUB)),
        "partner",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        machine_hour_microusd=300_000,
        reason="Dearer",
    )
    spec = client.get(f"/api/v1/jobs/{queued.json()['id']}", headers=_as(MEMBER_SUB)).json()["spec"]
    assert not [name for name in spec if name.endswith("_usd_per_hour")]
    again = client.post(f"/api/v1/projects/{project.id}/jobs", json=spec, headers=_as(MEMBER_SUB))
    assert again.status_code == 201 and again.json()["max_usd_per_hour"] == "0.3000"


def test_the_api_takes_a_provider(client: TestClient, project, db_session, two) -> None:
    queued = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "provider": "Cloud"}, headers=_as(MEMBER_SUB)
    )
    assert queued.status_code == 201, queued.text
    assert queued.json()["provider"] == "cloud"
    assert [job.provider for job in _jobs(db_session, project)] == ["cloud"]


def test_the_api_needs_one_with_two_enabled(client: TestClient, project, two) -> None:
    missing = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB))
    assert missing.status_code == 422 and "vast, cloud" in missing.text


def test_the_api_refuses_a_provider_that_isnt_a_name(client: TestClient, project, two) -> None:
    bad = client.post(f"/api/v1/projects/{project.id}/jobs", json={**JOB, "provider": 3}, headers=_as(MEMBER_SUB))
    assert bad.status_code == 422 and "provider" in bad.text


def test_only_the_team_may_submit_with_a_provider(client: TestClient, project, db_session, two) -> None:
    refused = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "provider": "vast"}, headers=_as(REVIEWER_SUB)
    )
    assert refused.status_code == 403 and _jobs(db_session, project) == []


# -- The admin's list --------------------------------------------------------------------------------------


def test_an_admin_limits_a_project_to_some_providers(client: TestClient, login_as, project, db_session, two) -> None:
    login_as(ADMIN_SUB)
    page = client.get(f"/admin/compute/projects/{project.id}").text
    assert 'id="providers"' in page and "Every enabled provider" in page

    response = client.post(
        f"/admin/compute/projects/{project.id}/providers",
        data={"mode": "only", "provider": "vast", "reason": "Vast only", "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert provider_settings.allowed_for(db_session, project) == ["vast"]

    missing = client.post(
        f"/admin/compute/projects/{project.id}/providers",
        data={"mode": "all", "reason": "", "csrf_token": get_csrf_token(page)},
    )
    assert missing.status_code == 422 and "A reason is required." in missing.text

    client.post(
        f"/admin/compute/projects/{project.id}/providers",
        data={"mode": "all", "reason": "Any", "csrf_token": get_csrf_token(page)},
    )
    assert provider_settings.allowed_for(db_session, project) is None


def test_only_admins_change_a_projects_providers(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    token = get_csrf_token(client.get(f"/projects/{project.id}").text)
    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        response = client.post(
            f"/admin/compute/projects/{project.id}/providers",
            data={"mode": "only", "provider": "vast", "reason": "r", "csrf_token": token},
        )
        assert response.status_code == 403
    assert provider_settings.allowed_for(db_session, project) is None
