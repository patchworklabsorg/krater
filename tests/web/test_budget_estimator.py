"""Tests for the budget estimator: the JSON endpoint (`/pricing/estimate`), the no-JS "Estimate" submit
on the proposal/amendment draft form, server-side recompute (never trusting a client-sent rate), an
unknown GPU key as a field error, and the stored breakdown shown to reviewers.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import ComputeProviderSettings, GpuPrice, ProjectRevision
from krater.web import application_form, estimator_form
from tests.conftest import MEMBER_SUB, get_csrf_token


def _seed_price(
    session: Session, *, name: str = "A100", count: int = 1, median_cents: int = 100, spot_cents=35
) -> GpuPrice:
    price = GpuPrice(
        accelerator_name=name,
        accelerator_count=count,
        vram_gib=40.0,
        vcpus_typical=32.0,
        memory_gib_typical=128.0,
        on_demand_min_cents=median_cents - 5,
        on_demand_median_cents=median_cents,
        spot_min_cents=spot_cents,
        offer_count=2,
        refreshed_at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    session.add(price)
    session.flush()
    return price


# --------------------------------------------------------------------------------------------------
# /pricing/estimate (JSON, used by the JS widget)
# --------------------------------------------------------------------------------------------------


def test_estimate_endpoint_requires_sign_in(client: TestClient) -> None:
    # No session at all, so the CSRF check (run as a route dependency) rejects it before `fresh_actor`
    # would even get a chance to redirect -- the same layering every other CSRF-protected POST has.
    response = client.post("/pricing/estimate", data={})
    assert response.status_code == 403


def test_estimate_endpoint_computes_from_current_prices(client: TestClient, login_as, db_session: Session) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/pricing/estimate",
        data={
            "csrf_token": csrf,
            "estimator_gpu": "A100:1",
            "estimator_hours": "40",
            "estimator_basis": "on_demand",
            "estimator_margin_percent": "20",
        },
    )

    assert response.status_code == 200
    body = response.json()
    # 110c * 1 * 40h = 4400c, +20% = 5280c = $52.80
    assert body["total_dollars"] == "52.80"
    assert "A100" in body["summary"]
    assert "$1.10/hr" in body["summary"]


def test_estimate_endpoint_prices_a_cpu_only_machine_at_the_teams_price(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    fields = {
        "csrf_token": csrf,
        "estimator_gpu": "cpu",
        "estimator_cpu_cores": "32",
        "estimator_cpu_memory_gb": "64",
        "estimator_hours": "100",
        "estimator_basis": "spot",
        "estimator_margin_percent": "10",
    }

    default = client.post("/pricing/estimate", data=fields)
    response = client.post("/pricing/estimate", data={**fields, "estimator_rate": "0.15"})

    # With no admin price, Krater's default: 32 cores x $0.05 x 100h = $160.00, +10% = $176.00. RAM isn't priced.
    assert default.status_code == 200
    assert default.json()["total_dollars"] == "176.00"
    assert response.status_code == 200
    body = response.json()
    # $0.15 x 100h = $15.00, +10% = $16.50: the whole machine's price, not per core.
    assert body["total_dollars"] == "16.50"
    assert body["summary"].startswith("CPU only, 32 cores, 64 GB RAM × 100h at $0.15/hr (interruptible)")


def test_estimate_endpoint_prices_every_cpu_instance(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    fields = {
        "csrf_token": csrf,
        "estimator_gpu": "cpu",
        "estimator_cpu_cores": "4",
        "estimator_cpu_memory_gb": "8",
        "estimator_cpu_instances": "100",
        "estimator_hours": "10",
        "estimator_basis": "on_demand",
        "estimator_margin_percent": "0",
        "estimator_rate": "0.02",
    }

    response = client.post("/pricing/estimate", data=fields)

    assert response.status_code == 200
    body = response.json()
    # $0.02 an instance-hour x 100 instances x 10h = $20.00
    assert body["total_dollars"] == "20.00"
    assert body["summary"].startswith(
        "CPU only, 100 instances of 4 cores, 8 GB RAM each × 10h at $0.02/hr each, $2.00/hr in all (on-demand)"
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"estimator_cpu_memory_gb": ""}, "estimator_cpu_memory_gb"),
        ({"estimator_cpu_memory_gb": "4096"}, "estimator_cpu_memory_gb"),
        ({"estimator_cpu_instances": "0"}, "estimator_cpu_instances"),
        ({"estimator_cpu_instances": "1.5"}, "estimator_cpu_instances"),
    ],
)
def test_a_cpu_only_estimate_needs_ram_and_a_whole_number_of_instances(
    client: TestClient, login_as, changes: dict, field: str
) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    fields = {
        "csrf_token": csrf,
        "estimator_gpu": "cpu",
        "estimator_cpu_cores": "4",
        "estimator_cpu_memory_gb": "8",
        "estimator_hours": "10",
        "estimator_rate": "0.02",
        **changes,
    }

    response = client.post("/pricing/estimate", data=fields)

    assert response.status_code == 422
    assert set(response.json()["errors"]) == {field}


def test_estimate_endpoint_unknown_gpu_key_is_a_field_error(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/pricing/estimate",
        data={
            "csrf_token": csrf,
            "estimator_gpu": "NOT-A-REAL-GPU:1",
            "estimator_hours": "10",
            "estimator_basis": "on_demand",
            "estimator_margin_percent": "20",
        },
    )

    assert response.status_code == 422
    assert "estimator_gpu" in response.json()["errors"]


@pytest.mark.parametrize(
    ("hours", "margin", "field"),
    [
        ("nan", "20", "estimator_hours"),
        ("1e308", "20", "estimator_hours"),
        ("40", "inf", "estimator_margin_percent"),
    ],
)
def test_estimate_endpoint_refuses_non_finite_numbers(
    client: TestClient, login_as, db_session: Session, hours, margin, field
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    csrf = get_csrf_token(client.get("/projects/new").text)

    response = client.post(
        "/pricing/estimate",
        data={
            "csrf_token": csrf,
            "estimator_gpu": "A100:1",
            "estimator_hours": hours,
            "estimator_basis": "on_demand",
            "estimator_margin_percent": margin,
        },
    )

    assert response.status_code == 422
    assert field in response.json()["errors"]


def test_estimate_endpoint_ignores_any_client_sent_rate_or_total(
    client: TestClient, login_as, db_session: Session
) -> None:
    """The endpoint takes no rate/total input at all -- only the choice of GPU/hours/basis/margin -- so
    a spoofed extra field can't influence the computed figure; it's silently ignored like any other
    unrecognized form field."""
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/pricing/estimate",
        data={
            "csrf_token": csrf,
            "estimator_gpu": "A100:1",
            "estimator_hours": "40",
            "estimator_basis": "on_demand",
            "estimator_margin_percent": "20",
            # Not a real field the server reads -- an attempt to smuggle a different total.
            "total_dollars": "0.01",
            "rate_cents": "1",
        },
    )

    assert response.status_code == 200
    assert response.json()["total_dollars"] == "52.80"


# --------------------------------------------------------------------------------------------------
# No-JS "Estimate" submit on /projects/new and /projects/{id}/edit
# --------------------------------------------------------------------------------------------------


def test_new_project_estimate_submit_fills_budget_field_without_creating_a_project(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "write_up": "notes",
            "form_action": "estimate_poc",
            "poc_gpu": "A100:1",
            "poc_hours": "40",
            "poc_basis": "on_demand",
            "poc_margin_percent": "20",
        },
    )

    assert response.status_code == 200
    assert 'value="52.80"' in response.text
    assert "Estimate:" in response.text
    assert "Rover" in response.text  # other typed fields aren't lost


def test_new_project_estimate_submit_unknown_gpu_is_a_field_error(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "form_action": "estimate_poc",
            "poc_gpu": "NOT-A-REAL-GPU:1",
            "poc_hours": "10",
            "poc_basis": "on_demand",
            "poc_margin_percent": "20",
        },
    )

    assert response.status_code == 422
    assert "No current pricing for" in response.text


# --------------------------------------------------------------------------------------------------
# Server-side recompute at save time; stored breakdown; mismatch flag
# --------------------------------------------------------------------------------------------------


def test_save_recomputes_the_estimate_from_current_prices_not_the_earlier_preview(
    client: TestClient, login_as, db_session: Session
) -> None:
    """Even if the price changed between the "Estimate" preview and clicking "Save draft", the stored
    breakdown reflects the rate at *save* time -- never a figure carried over from the client."""
    login_as(MEMBER_SUB)
    price = _seed_price(db_session, name="A100", count=1, median_cents=100)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    # A price update lands between the member previewing an estimate and actually saving the draft.
    price.on_demand_median_cents = 200
    db_session.flush()

    response = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "write_up": "notes",
            "poc_budget": "1.00",  # whatever the (stale) preview had filled in, ignored below
            "form_action": "save",
            "poc_gpu": "A100:1",
            "poc_hours": "10",
            "poc_basis": "on_demand",
            "poc_margin_percent": "0",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    project_id = response.headers["location"].removeprefix("/projects/")
    revision = db_session.query(ProjectRevision).filter_by(project_id=project_id).one()
    assert revision.budget_estimate is not None
    # 200c (the *new* price) * 1 * 10h = 2000c -- not 1000c (the stale price).
    assert revision.budget_estimate["rate_cents"] == 200
    assert revision.budget_estimate["total_cents"] == 2000


def test_estimate_breakdown_is_shown_to_reviewers_on_the_project_page(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    create = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "write_up": "notes",
            "form_action": "save",
            "poc_gpu": "A100:1",
            "poc_hours": "40",
            "poc_basis": "on_demand",
            "poc_margin_percent": "20",
        },
        follow_redirects=False,
    )
    project_id = create.headers["location"].removeprefix("/projects/")

    detail = client.get(f"/projects/{project_id}")

    assert detail.status_code == 200
    assert "Estimate:" in detail.text
    assert "$1.10/hr" in detail.text


def test_estimate_mismatch_is_flagged_when_requested_budget_differs_a_lot(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    create = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "write_up": "notes",
            "form_action": "save",
            "poc_gpu": "A100:1",
            "poc_hours": "40",
            "poc_basis": "on_demand",
            "poc_margin_percent": "20",
        },
        follow_redirects=False,
    )
    project_id = create.headers["location"].removeprefix("/projects/")

    edit_page = client.get(f"/projects/{project_id}/edit")
    csrf2 = get_csrf_token(edit_page.text)
    # Estimate was $52.80; hand-override the requested budget to something wildly different.
    client.post(
        f"/projects/{project_id}/edit",
        data={
            "csrf_token": csrf2,
            "title": "Rover",
            "write_up": "notes",
            "poc_budget": "5000.00",
            "poc_gpu": "A100:1",
            "poc_hours": "40",
            "poc_basis": "on_demand",
            "poc_margin_percent": "20",
            "form_action": "save",
        },
        follow_redirects=False,
    )

    detail = client.get(f"/projects/{project_id}")

    assert "The requested amount differs a lot from the estimate." in detail.text


# --------------------------------------------------------------------------------------------------
# No JS: the page still works with the estimator fieldset present but unused
# --------------------------------------------------------------------------------------------------


def test_new_project_page_renders_estimator_fieldset_with_no_pricing_yet(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)

    response = client.get("/projects/new")

    assert response.status_code == 200
    assert "Proof of concept" in response.text and "Finished product" in response.text
    # With no prices yet, a card can still be estimated at the team's own price.
    assert "Another card (give its price)" in response.text


def test_creating_a_project_without_using_the_estimator_stores_no_estimate(
    client: TestClient, login_as, db_session: Session
) -> None:
    login_as(MEMBER_SUB)
    form = client.get("/projects/new")
    csrf = get_csrf_token(form.text)

    response = client.post(
        "/projects/new",
        data={
            "csrf_token": csrf,
            "title": "Rover",
            "write_up": "notes",
            "poc_budget": "500.00",
            "form_action": "save",
        },
        follow_redirects=False,
    )

    project_id = response.headers["location"].removeprefix("/projects/")
    revision = db_session.query(ProjectRevision).filter_by(project_id=project_id).one()
    assert revision.budget_estimate is None


def test_the_estimator_starts_on_interruptible(client: TestClient, login_as, db_session: Session) -> None:
    # Interruptible is what Krater Compute rents by default, so it's the estimator's default too, catalog or not.
    login_as(MEMBER_SUB)
    _seed_price(db_session, name="A100", count=1, median_cents=110, spot_cents=None)

    page = client.get("/projects/new").text

    assert 'value="spot" selected' in page
    assert "Interruptible (Krater's default)" in page
    assert page.index('value="spot"') < page.index('value="on_demand"')


# --------------------------------------------------------------------------------------------------
# Partner compute: one price for an hour of a machine, times the machines at once
# --------------------------------------------------------------------------------------------------


@pytest.fixture
def partner_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "partner"])


def _partner_fields(**changes: str) -> dict[str, str]:
    return {
        "where": "partner",
        "machines": "8",
        "gpu": "A100:2",
        "hours": "10",
        "margin_percent": "20",
        **changes,
    }


def _estimate(client: TestClient, **changes: str):
    csrf = get_csrf_token(client.get("/projects/new").text)
    fields = {f"estimator_{name}": value for name, value in _partner_fields(**changes).items()}
    return client.post("/pricing/estimate", data={"csrf_token": csrf, **fields})


def test_partner_compute_is_priced_by_the_machine_not_by_its_gpus(
    client: TestClient, login_as, db_session: Session, partner_on
) -> None:
    _seed_price(db_session, count=2, median_cents=800)
    login_as(MEMBER_SUB)

    # A rental and a price left over from a rented machine don't count.
    body = _estimate(client, basis="on_demand", rate="9").json()

    # $0.15 x 8 machines x 10h = $12.00, +20% = $14.40
    assert body["total_dollars"] == "14.40"
    assert body["summary"] == (
        "Partner compute, 8 machines with 2× A100 each × 10h at $0.15/hr each, $1.20/hr in all + 20% margin = $14.40 "
        "(one price for a machine, whatever its GPUs; data and disk included)"
    )
    one = _estimate(client, machines="1", margin_percent="0").json()
    assert one["total_dollars"] == "1.50"
    assert one["summary"].startswith("Partner compute, 1 machine with 2× A100 × 10h at $0.15/hr + 0% margin = $1.50")


def test_partner_compute_is_priced_as_admins_set_it(
    client: TestClient, login_as, db_session: Session, partner_on
) -> None:
    login_as(MEMBER_SUB)
    db_session.add(
        ComputeProviderSettings(provider="partner", machine_hour_microusd=255_000, price_multiplier_bp=5_000)
    )
    db_session.flush()

    body = _estimate(client, gpu="other", gpu_other="RTX A4000", gpu_count="2", margin_percent="0").json()

    # $0.255 at half = $0.1275; x 8 machines x 10h = $10.20
    assert body["total_dollars"] == "10.20"
    assert "8 machines with 2× RTX A4000 each × 10h at $0.1275/hr each, $1.02/hr in all" in body["summary"]


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"machines": "0"}, "estimator_machines"),
        ({"machines": "65"}, "estimator_machines"),
        ({"machines": "1.5"}, "estimator_machines"),
        ({"gpu": "cpu"}, "estimator_gpu"),
        ({"gpu": "other"}, "estimator_gpu_other"),
        ({"where": "moon"}, "estimator_where"),
    ],
)
def test_a_wrong_partner_estimate_is_a_field_error(
    client: TestClient, login_as, partner_on, changes: dict, field: str
) -> None:
    login_as(MEMBER_SUB)

    response = _estimate(client, **changes)

    assert response.status_code == 422
    assert set(response.json()["errors"]) == {field}


def test_partner_compute_is_only_offered_where_krater_has_it(client: TestClient, login_as, monkeypatch) -> None:
    login_as(MEMBER_SUB)
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast"])

    assert 'name="poc_where"' not in client.get("/projects/new").text
    assert set(_estimate(client).json()["errors"]) == {"estimator_where"}
    assert "Partner compute" not in client.get("/pricing").text

    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "partner"])
    page = client.get("/projects/new").text
    assert 'name="poc_where"' in page and "$0.15 an hour for each, whatever its GPUs." in page
    assert "$0.15 an hour, data and disk included" in " ".join(client.get("/pricing").text.split())


@pytest.mark.parametrize("gpu", [{"gpu": "A100:2"}, {"gpu": "other", "gpu_other": "RTX A4000", "gpu_count": "2"}])
def test_a_partner_estimate_survives_saving_reopening_and_saving_again(
    client: TestClient, login_as, db_session: Session, partner_on, monkeypatch, gpu: dict
) -> None:
    _seed_price(db_session, count=2)
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get("/projects/new").text)
    fields = {f"poc_{name}": value for name, value in _partner_fields(**gpu).items()}
    client.post("/projects/new", data={"csrf_token": csrf, "title": "Swarm", **fields}, follow_redirects=False)
    draft = db_session.query(ProjectRevision).one()
    stored = {**draft.budget_estimate}
    assert (stored["provider"], stored["machines"], stored["total_cents"]) == ("partner", 8, 1440)
    assert draft.budget_requested_cents == 1440

    settings = get_settings()
    values = estimator_form.values_from_estimate(stored, settings, "poc")
    assert {name: values[f"poc_{name}"] for name in _partner_fields(**gpu)} == _partner_fields(**gpu)
    again = estimator_form.parse_prefixed(db_session, values, "poc").as_dict()
    assert {**again, "refreshed_at": None} == {**stored, "refreshed_at": None}

    # The draft keeps it, and shows what was chosen, after Krater's partner compute is off.
    monkeypatch.setattr(settings, "compute_providers", ["vast"])
    page = client.get(f"/projects/{draft.project_id}/edit").text
    assert '<option value="partner" selected>Partner compute</option>' in page
    posted = application_form.parse(db_session, values, settings, draft=draft)
    assert "poc_where" not in posted.errors | posted.estimate_errors
