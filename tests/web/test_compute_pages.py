"""The member's compute pages: a project's jobs, the submit form, a job's page and its actions, and price history."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeOutbid,
    GpuPriceSample,
    LivePrice,
    LiveQuote,
)
from krater.registry import FakeRegistry, get_registry
from krater.services import budget, compute_jobs
from krater.services.compute_jobs import JobSpec
from krater.storage.errors import StorageUnavailableError
from krater.weave import StubWeaveClient
from krater.web.charts import PricePoint, price_chart_svg
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for

FORM = {
    "name": "train",
    "kind": "job",
    "image": "ghcr.io/alice/train:v3",
    "command": "python train.py",
    "gpu": "RTX 3060",
    "num_gpus": "1",
    "disk_gb": "32",
    "target": "0.07",
    "max": "0.10",
    "interruptible": "on",
    "max_wait_minutes": "720",
    "on_max_wait": "keep_waiting",
    "max_runtime_minutes": "480",
}


@pytest.fixture(autouse=True)
def vast_mode(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    return approved_project(member, reviewer)


def _job(db_session, project, member, **overrides) -> ComputeJob:
    spec = {
        "name": "train",
        "image": "ghcr.io/alice/train:v3",
        "command": "python train.py",
        "gpu_names": ("RTX 3060",),
        "target_microusd": 70_000,
        "max_microusd": 100_000,
        **overrides,
    }
    return compute_jobs.submit_job(
        db_session,
        actor_for(member),
        project=project,
        spec=JobSpec(**spec),
        cap_cents=500,
        now=datetime.now(UTC),
        weave_client=StubWeaveClient(),  # the bundled fixture: every member there is verified
    )


def test_the_pages_exist_only_with_compute_on_vast(client: TestClient, login_as, project, monkeypatch) -> None:
    login_as(MEMBER_SUB)
    monkeypatch.setattr(get_settings(), "compute_mode", "off")

    assert client.get(f"/projects/{project.id}/compute").status_code == 404


def test_the_team_reviewers_and_admins_see_a_projects_jobs(client: TestClient, login_as, project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    _job(db_session, project, member, name="nightly-train")

    assert "nightly-train" in client.get(f"/projects/{project.id}/compute").text
    login_as(REVIEWER_SUB)
    assert "nightly-train" in client.get(f"/projects/{project.id}/compute").text
    login_as(ADMIN_SUB)
    assert "nightly-train" in client.get(f"/projects/{project.id}/compute").text
    login_as(OTHER_MEMBER_SUB)
    assert client.get(f"/projects/{project.id}/compute").status_code == 404


def test_the_project_page_links_to_compute(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    assert f"/projects/{project.id}/compute" in client.get(f"/projects/{project.id}").text


def test_a_member_queues_a_job(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")
    assert page.status_code == 200

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    job = db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)).one()
    assert job.state is ComputeJobState.QUEUED
    assert (job.target_microusd, job.max_microusd, job.interruptible) == (70_000, 100_000, True)
    assert job.gpu_names == ["RTX 3060"]
    assert response.headers["location"] == f"/projects/{project.id}/compute/{job.id}"


def test_the_compute_pages_say_what_budget_a_new_job_can_count_on(
    client: TestClient, login_as, project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    left = budget.remaining_cents(db_session, project)
    pages = [f"/projects/{project.id}/compute", f"/projects/{project.id}/compute/new"]
    for page in pages:
        assert f"<strong>${left / 100:,.2f}</strong> of the budget is left.</p>" in client.get(page).text

    job = _job(db_session, project, member)
    job.state, job.hold_cents, job.spend_cents = ComputeJobState.RUNNING, 300, 100
    db_session.flush()
    for page in pages:
        said = client.get(page).text
        assert "may still use $2.00 of it" in said
        assert f"a new one can count on <strong>${(left - 200) / 100:,.2f}</strong>" in said


def test_compute_is_held_until_the_team_is_verified(
    client: TestClient, login_as, project, db_session, weave_stub: StubWeaveClient
) -> None:
    login_as(MEMBER_SUB)
    weave_stub.set_verification_status(MEMBER_SUB, "pending")
    page = client.get(f"/projects/{project.id}/compute/new")
    assert "compute is held until every team member has passed ID verification in Weave" in page.text
    assert "Mia Member (PWLMEMBERONE): ID verification in Weave is still in review" in page.text

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )

    assert response.status_code == 409  # the form comes back filled in, saying why
    assert db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)).first() is None
    assert "compute is held until every team member is cleared in Weave" in response.text
    assert "python train.py" in response.text
    weave_stub.set_verification_status(MEMBER_SUB, "verified")
    assert "guardian-banner" not in client.get(f"/projects/{project.id}/compute/new").text


def test_a_jobs_page_lists_events_in_the_order_they_happened(client: TestClient, login_as, project, db_session) -> None:
    """A scheduler pass stamps its events with the time it began: before the job was queued, and all the same."""
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    queued_at = db_session.scalars(sa.select(ComputeEvent.at).where(ComputeEvent.job_id == job.id)).one()
    for message in ("First try", "Second try", "Rented it"):
        db_session.add(
            ComputeEvent(job_id=job.id, kind="x", message=message, payload={}, at=queued_at - timedelta(seconds=5))
        )
        db_session.flush()

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert page.index("Rented it") < page.index("Second try") < page.index("First try") < page.rindex("Queued.")


def test_a_bad_form_is_shown_again_with_the_errors(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "target": "0.20", "max": "0.10", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert "The target can&#39;t be above the max price." in response.text
    assert 'value="ghcr.io/alice/train:v3"' in response.text
    assert db_session.scalars(sa.select(ComputeJob)).all() == []


@pytest.mark.parametrize(
    ("kind", "command", "name"),
    [
        ("job", "python src/train.py --lr 3e-4", "train"),
        ("job", "pip install x\nbash ./run-all.v2.sh a.json", "run-all.v2"),
        ("job", "nvidia-smi", "job"),
        ("job", None, "job"),
        ("job", "a" * 1_000_000, "job"),  # at once: this took minutes when each letter was tried as the start
        ("box", "python train.py", "box-1"),
    ],
)
def test_a_blank_name_comes_from_the_command(db_session, project, kind, command, name) -> None:
    started = time.monotonic()
    assert compute_jobs.default_name(db_session, project.id, ComputeJobKind(kind), command) == name
    assert time.monotonic() - started < 5


def test_a_job_can_be_queued_without_a_name(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    token = get_csrf_token(client.get(f"/projects/{project.id}/compute/new").text)
    form = {**FORM, "name": " ", "command": "python train.py", "csrf_token": token}

    response = client.post(f"/projects/{project.id}/compute", data=form, follow_redirects=False)

    assert response.status_code == 303
    assert db_session.scalars(sa.select(ComputeJob.name)).all() == ["train"]


def test_the_project_page_says_what_runs_now(client: TestClient, login_as, project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    assert "run jobs and SSH boxes on this project" in client.get(f"/projects/{project.id}").text
    for state in ("running", "queued", "queued", "failed"):
        _job(db_session, project, member).state = ComputeJobState(state)
    db_session.commit()

    page = " ".join(client.get(f"/projects/{project.id}").text.split())

    assert "<strong>1 running</strong>, <strong>2 queued</strong>." in page
    assert "failed</strong>" not in page


def test_the_address_of_all_projects_leads_home(client: TestClient) -> None:
    response = client.get("/projects", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/")


def test_the_form_starts_with_a_public_image(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{project.id}/compute/new").text

    assert f'name="image" placeholder="{compute_jobs.DEFAULT_IMAGE}" value="{compute_jobs.DEFAULT_IMAGE}"' in page


def test_an_image_its_registry_refuses_isnt_queued(client: TestClient, login_as, project, db_session) -> None:
    """Production, 2026-11-12: a box named the guide's example image with a full stop after it, and machines were
    rented for it one after another. The registry is asked first now."""
    registry = FakeRegistry()
    registry.missing.add("ghcr.io/you/train:v1.")
    client.app.dependency_overrides[get_registry] = lambda: registry
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "image": "ghcr.io/you/train:v1.", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert "ghcr.io/you/train:v1. can&#39;t be pulled: ghcr.io has no you/train:v1.." in response.text
    assert db_session.scalars(sa.select(ComputeJob)).all() == []
    assert ("resolve", "ghcr.io/you/train:v1.") in registry.calls


def test_a_web_address_for_an_image_is_refused_with_its_name(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "image": "https://hub.docker.com/r/pytorch/pytorch", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert "not a web address: for that page, pytorch/pytorch," in response.text
    assert db_session.scalars(sa.select(ComputeJob)).all() == []


def test_the_form_offers_a_limit_order_first(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{project.id}/compute/new")

    assert 'name="order" value="limit" data-role="order-choice" checked' in page.text
    assert "/static/js/compute-form.js" in page.text


def test_a_member_places_a_limit_order(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={
            **FORM,
            "order": "limit",
            "limit": "0.08",
            "target": "",
            "max": "",
            "csrf_token": get_csrf_token(page.text),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    job = db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)).one()
    assert (job.target_microusd, job.max_microusd, job.on_outbid) == (80_000, 80_000, ComputeOutbid.HOLD)
    assert job.is_limit_order
    shown = client.get(response.headers["location"])
    assert "limit order at $0.0800/h" in shown.text


def test_a_limit_over_the_cap_is_shown_on_the_limit(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "order": "limit", "limit": "900", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert 'name="order" value="limit" data-role="order-choice" checked' in response.text
    assert "hourly cap" in response.text.split('id="job-limit"')[1].split("</div>")[0]


def test_submitting_needs_the_csrf_token(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    assert client.post(f"/projects/{project.id}/compute", data=FORM).status_code == 403


def test_only_the_team_can_open_the_form_or_submit(client: TestClient, login_as, project) -> None:
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}")

    assert client.get(f"/projects/{project.id}/compute/new").status_code == 403
    response = client.post(f"/projects/{project.id}/compute", data={**FORM, "csrf_token": get_csrf_token(page.text)})
    assert response.status_code == 403


def test_a_box_page_shows_how_to_connect_and_can_be_stopped(client: TestClient, login_as, project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member, kind=ComputeJobKind.BOX, command=None)
    job.state = ComputeJobState.RUNNING
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=1,
            label="krater-job-x-1",
            provider_instance_id=123,
            state=ComputeInstanceState.RUNNING,
            provider_offer_id="1",
            gpu_name="RTX 3060",
            interruptible=True,
            gpu_microusd=55_000,
            disk_microusd=8_767,
            ssh_host="198.51.100.7",
            ssh_port=41022,
        )
    )
    db_session.flush()

    page = client.get(f"/projects/{project.id}/compute/{job.id}")
    assert "ssh -p 41022 root@198.51.100.7" in page.text
    assert "$0.0638/h" in page.text

    response = client.post(
        f"/projects/{project.id}/compute/{job.id}/stop",
        data={"csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    db_session.refresh(job)
    assert job.instances[0].stop_requested_at is not None


def _box(db_session, project, member, state: ComputeInstanceState) -> ComputeJob:
    job = _job(db_session, project, member, kind=ComputeJobKind.BOX, command=None)
    job.state = ComputeJobState.STOPPED if state is ComputeInstanceState.STOPPED else ComputeJobState.RUNNING
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=1,
            label="krater-job-x-1",
            provider_instance_id=123,
            state=state,
            provider_offer_id="1",
            gpu_name="RTX 3060",
            interruptible=True,
            gpu_microusd=55_000,
            disk_microusd=8_767,
            stopped_at=datetime(2026, 11, 13, 9, 30, tzinfo=UTC) if state is ComputeInstanceState.STOPPED else None,
            last_synced_at=datetime(2026, 11, 13, 9, 29, tzinfo=UTC),
        )
    )
    db_session.flush()
    return job


def _text_with_times(html: str) -> str:
    """The page on one line, with each `<time>` as its words."""
    return " ".join(re.sub(r"</?time[^>]*>", "", html).split())


def test_a_stopped_box_page_says_what_it_costs_now_and_when_it_is_destroyed(
    client: TestClient, login_as, project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    job = _box(db_session, project, member, ComputeInstanceState.STOPPED)
    db_session.add(  # it was warned on time, so it is destroyed on time
        ComputeEvent(job_id=job.id, kind="destroy_soon", message="", at=datetime(2026, 11, 14, 8, 30, tzinfo=UTC))
    )
    db_session.flush()

    page = _text_with_times(client.get(f"/projects/{project.id}/compute/{job.id}").text)

    assert "$0.0088/h while stopped" in page and "about $0.22 a day" in page  # 8,767 µ$/h × 24, rounded up
    assert "Running, it's $0.0638/h" in page
    assert "at 2026-11-14 09:30 UTC unless you resume it" in page  # 24 hours after it stopped
    assert "2026-11-13 09:29 UTC" in page  # the last save of /workspace
    assert "End box destroys the stopped machine and its disk now, which ends the disk charge" in page
    assert "Its saved <code>/workspace</code> stays in its workspace (saved 2026-11-13 09:29 UTC)" in page


def test_a_running_box_page_says_end_now_loses_work_since_the_last_save(
    client: TestClient, login_as, project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    job = _box(db_session, project, member, ComputeInstanceState.RUNNING)

    page = _text_with_times(client.get(f"/projects/{project.id}/compute/{job.id}").text)

    assert "while stopped" not in page and "unless you resume it" not in page
    assert "<strong>End now</strong> destroys it at once, without a save: work since the last one (09:29 UTC)" in page
    assert "<strong>End box</strong> saves <code>/workspace</code> first, then destroys the machine" in page
    assert "every 10 minutes while the box runs" in page


def test_cancel_from_the_job_page(client: TestClient, login_as, project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    page = client.get(f"/projects/{project.id}/compute/{job.id}")

    client.post(f"/projects/{project.id}/compute/{job.id}/cancel", data={"csrf_token": get_csrf_token(page.text)})

    db_session.refresh(job)
    assert job.state is ComputeJobState.CANCELLED


def test_an_outsider_cannot_act_on_a_job(client: TestClient, login_as, project, db_session) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    login_as(OTHER_MEMBER_SUB)
    page = client.get("/pricing/history")

    response = client.post(
        f"/projects/{project.id}/compute/{job.id}/cancel", data={"csrf_token": get_csrf_token(page.text)}
    )

    assert response.status_code == 404
    db_session.refresh(job)
    assert job.state is ComputeJobState.QUEUED


def test_an_estimate_asks_the_worker_for_live_prices_and_the_page_polls(
    client: TestClient, login_as, project, db_session, monkeypatch
) -> None:
    """Paul, 2026-11-13: "you can't know what is the best option right now". The estimate starts a live check."""
    from krater.web import live_quote

    kicked: list[str] = []
    monkeypatch.setattr(live_quote, "kick_live_quote", kicked.append)
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "action": "estimate", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 200
    assert "Checking Vast&#39;s prices for this job now…" in response.text
    quote = db_session.scalars(sa.select(LiveQuote)).one()
    assert kicked == [quote.key]
    assert quote.shape["gpu_names"] == ["RTX 3060"] and quote.shape["rental_type"] == "bid"
    url = f"/projects/{project.id}/compute/quotes/{quote.key}"
    assert f'data-url="{url}"' in response.text
    assert client.get(url).json()["status"] == "checking"

    quote.checked_at, quote.cheapest_microusd = datetime.now(UTC), 61_000
    quote.offers = [{"gpu": "RTX 3060", "full_microusd": 61_000}]
    db_session.flush()
    answer = client.get(url).json()
    assert answer["status"] == "ready" and "$0.0610/h" in answer["text"]

    login_as(OTHER_MEMBER_SUB)
    assert client.get(url).status_code == 404
    login_as(REVIEWER_SUB)
    assert client.get(url).status_code in (403, 404)


def test_the_forms_prices_say_when_krater_checked_them(client: TestClient, login_as, project, db_session) -> None:
    """Paul, 2026-11-13: "Prices right now" read as live, and its range as an average. It's Krater's hourly check."""
    login_as(MEMBER_SUB)
    sampled = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=41)
    db_session.add(
        GpuPriceSample(
            sampled_at=sampled,
            gpu_name="A100 SXM4",
            rental_type="ondemand",
            num_gpus=1,
            disk_gb=32,
            offer_count=4,
            truncated=False,
            min_microusd=551_100,
            p10_microusd=551_100,
            median_microusd=780_900,
        )
    )
    db_session.flush()

    page = _text_with_times(client.get(f"/projects/{project.id}/compute/new").text)

    assert f"Prices at {sampled.strftime('%H:%M UTC')}" in page and "Prices right now" not in page
    assert "Checked 41 minutes ago." in page
    assert "rents the cheapest offer that fits it then" in page
    assert "Cheapest then" in page and "Cheaper offers (10th to 50th percentile)" in page


def test_opening_the_form_checks_the_cheapest_prices_now(
    client: TestClient, login_as, project, db_session, monkeypatch
) -> None:
    """Paul, 2026-11-13: the snapshot wasn't current when he rented. Opening the form searches Vast again."""
    from krater.web import live_quote

    kicks: list[int] = []
    monkeypatch.setattr(live_quote, "kick_live_table", lambda: kicks.append(1))
    db_session.add(
        GpuPriceSample(
            sampled_at=datetime.now(UTC) - timedelta(minutes=41),
            gpu_name="A100 SXM4",
            rental_type="ondemand",
            num_gpus=1,
            disk_gb=32,
            offer_count=4,
            truncated=False,
            min_microusd=551_100,
            p10_microusd=551_100,
            median_microusd=780_900,
        )
    )
    db_session.flush()
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{project.id}/compute/new").text

    assert kicks == [1]
    assert "Cheapest now" in page and 'data-live="A100 SXM4|ondemand"' in page and "checking…" in page
    url = f"/projects/{project.id}/compute/live-prices"
    assert f'data-url="{url}"' in page
    client.get(f"/projects/{project.id}/compute/new")
    assert kicks == [1]  # already asked for

    row = db_session.get(LivePrice, ("A100 SXM4", "ondemand"))
    row.checked_at, row.cheapest_microusd = datetime.now(UTC), 404_400
    db_session.flush()
    answer = client.get(url).json()
    assert answer["rows"]["A100 SXM4|ondemand"]["text"] == "$0.4044/h"

    login_as(OTHER_MEMBER_SUB)
    assert client.get(url).status_code == 404


def test_price_history_draws_the_chart_and_a_table(client: TestClient, db_session) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    for n in range(6):
        db_session.add(
            GpuPriceSample(
                sampled_at=now - timedelta(hours=n),
                gpu_name="RTX 4090",
                rental_type="bid",
                num_gpus=1,
                disk_gb=32,
                offer_count=40,
                truncated=False,
                min_microusd=200_000 + n * 1000,
                p10_microusd=220_000,
                median_microusd=260_000,
            )
        )
    db_session.flush()

    page = client.get("/pricing/history?gpu=RTX%204090&rental=bid&days=1")

    assert page.status_code == 200
    assert '<svg class="chart"' in page.text and "chart__band" in page.text
    assert "Cheapest offer" in page.text and "$0.2000/h" in page.text


def test_price_history_lists_every_model_at_the_last_check(client: TestClient, db_session) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    for gpu, offers, cheapest in (("A100 SXM4", 4, 551_100), ("RTX 4090", 40, 200_000), ("L4", 0, None)):
        db_session.add(
            GpuPriceSample(
                sampled_at=now,
                gpu_name=gpu,
                rental_type="ondemand",
                num_gpus=1,
                disk_gb=32,
                offer_count=offers,
                truncated=False,
                min_microusd=cheapest,
                median_microusd=cheapest,
            )
        )
    db_session.flush()

    listed = client.get("/pricing/history").text.split('id="latest"')[1]

    assert listed.index("RTX 4090") < listed.index("A100 SXM4") < listed.index("Nobody offered these: L4.")
    assert "Not enough samples" in client.get("/pricing/history?gpu=H200").text


def test_the_chart_needs_two_points() -> None:
    now = datetime(2026, 10, 11, tzinfo=UTC)
    assert price_chart_svg([PricePoint(now, 1, 2, 3)], title="t") == ""
    svg = price_chart_svg(
        [PricePoint(now, 100_000, 120_000, 150_000), PricePoint(now + timedelta(hours=1), 90_000, 110_000, 140_000)],
        title="RTX & co",
    )
    assert 'aria-label="RTX &amp; co"' in svg
    assert svg.count("<polyline") == 1 and svg.count("<polygon") == 1


# -- Project secrets -------------------------------------------------------------------------------------------


@pytest.fixture
def secrets_key(monkeypatch) -> None:
    from cryptography.fernet import Fernet

    monkeypatch.setattr(get_settings(), "project_secrets_key", Fernet.generate_key().decode())


def test_the_team_saves_a_secret_and_never_sees_it_again(
    client: TestClient, login_as, project, db_session, secrets_key
) -> None:
    from krater.services import project_secrets

    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute")
    assert "Save secret" in page.text

    response = client.post(
        f"/projects/{project.id}/compute/secrets",
        data={"name": "HF_TOKEN", "value": "hf_abc123", "csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert project_secrets.environment(db_session, project.id, get_settings()) == {"HF_TOKEN": "hf_abc123"}
    shown = client.get(f"/projects/{project.id}/compute").text
    assert "HF_TOKEN" in shown and "hf_abc123" not in shown


def test_a_bad_secret_name_is_shown_again_without_its_value(client: TestClient, login_as, project, secrets_key) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute")

    response = client.post(
        f"/projects/{project.id}/compute/secrets",
        data={"name": "KRATER_JOB_TOKEN", "value": "hf_abc123", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert "used by Krater" in response.text
    assert "hf_abc123" not in response.text


def test_reviewers_see_secret_names_but_cannot_change_them(
    client: TestClient, login_as, project, db_session, secrets_key
) -> None:
    from krater.services import project_secrets

    member = login_as(MEMBER_SUB)
    project_secrets.set_secret(
        db_session, actor_for(member), project=project, name="HF_TOKEN", value="v", settings=get_settings()
    )
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}/compute")
    assert "HF_TOKEN" in page.text and "Save secret" not in page.text

    token = get_csrf_token(page.text)
    set_response = client.post(
        f"/projects/{project.id}/compute/secrets", data={"name": "X", "value": "v", "csrf_token": token}
    )
    delete_response = client.post(f"/projects/{project.id}/compute/secrets/HF_TOKEN/delete", data={"csrf_token": token})

    assert set_response.status_code == 403 and delete_response.status_code == 403
    assert [s.name for s in project_secrets.list_secrets(db_session, project)] == ["HF_TOKEN"]


def test_the_team_deletes_a_secret(client: TestClient, login_as, project, db_session, secrets_key) -> None:
    from krater.services import project_secrets

    member = login_as(MEMBER_SUB)
    project_secrets.set_secret(
        db_session, actor_for(member), project=project, name="HF_TOKEN", value="v", settings=get_settings()
    )
    page = client.get(f"/projects/{project.id}/compute")

    response = client.post(
        f"/projects/{project.id}/compute/secrets/HF_TOKEN/delete",
        data={"csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert project_secrets.list_secrets(db_session, project) == []


def test_without_a_key_the_page_says_secrets_are_off(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{project.id}/compute")

    assert "Krater can't store secrets right now" in page.text
    assert "Save secret" not in page.text


# -- Output and files ----------------------------------------------------------------------------------


@pytest.fixture
def store(monkeypatch):
    from krater.storage.fake import FakeObjectStore

    fake = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.compute.get_compute_store", lambda: fake)
    return fake


def _stored(store, job, area, name, content: bytes) -> None:
    key = f"projects/{job.project_id}/jobs/{job.id}/{area}/{name}"
    store.put(key, content_type="", size_bytes=len(content), content=content)


def test_the_job_page_shows_the_output_and_the_files(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    _stored(store, job, "logs", "attempt-1.log", b"epoch 1 loss 0.42\n<b>not markup</b>\n")
    _stored(store, job, "outputs", "eval/score.txt", b"0.93\n")

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert "epoch 1 loss 0.42" in page
    assert '<pre class="log" data-scroll-end tabindex="0"' in page  # a long log opens at its end
    assert "&lt;b&gt;not markup&lt;/b&gt;" in page
    assert f"/projects/{project.id}/compute/{job.id}/files/outputs/eval/score.txt" in page
    assert f"krater download {job.id}" in page


def test_a_file_link_redirects_to_a_short_lived_url(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    _stored(store, job, "outputs", "eval/score.txt", b"0.93\n")
    base = f"/projects/{project.id}/compute/{job.id}/files"

    response = client.get(f"{base}/outputs/eval/score.txt", follow_redirects=False)
    missing = client.get(f"{base}/outputs/nope", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith(f"jobs/{job.id}/outputs/eval/score.txt?expires=900")
    assert missing.status_code == 404


def test_a_member_weave_dropped_can_no_longer_read_the_files(
    client: TestClient, login_as, project, db_session, store, weave_stub
) -> None:
    """Files are read with a live Weave check, not the roles from sign-in."""
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    _stored(store, job, "outputs", "x.txt", b"x")
    weave_stub.set_active(MEMBER_SUB, False)

    download = client.get(f"/projects/{project.id}/compute/{job.id}/files/outputs/x.txt", follow_redirects=False)

    assert download.status_code == 403


def test_reviewers_see_the_job_but_not_its_output(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    _stored(store, job, "logs", "attempt-1.log", b"private output\n")
    _stored(store, job, "outputs", "x.txt", b"x")
    login_as(REVIEWER_SUB)

    page = client.get(f"/projects/{project.id}/compute/{job.id}")
    download = client.get(f"/projects/{project.id}/compute/{job.id}/files/outputs/x.txt", follow_redirects=False)

    assert page.status_code == 200
    assert "private output" not in page.text
    assert download.status_code == 403


def test_the_form_asks_for_the_data_a_job_moves_and_names_the_cap(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{project.id}/compute/new")

    assert 'name="data_in_gb"' in page.text and 'name="data_out_gb"' in page.text
    assert "at most $20 per TB each way" in page.text
    assert 'name="confirm_transfer_cost"' not in page.text


def test_a_costly_transfer_estimate_is_confirmed_before_queuing(
    client: TestClient, login_as, project, db_session
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")
    data = {**FORM, "data_in_gb": "100000", "data_out_gb": "", "csrf_token": get_csrf_token(page.text)}

    warned = client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)

    assert warned.status_code == 200
    assert "Check the data transfer cost." in warned.text and "could cost up to $2,000.00" in warned.text
    assert 'name="confirm_transfer_cost"' in warned.text
    assert 'value="100000"' in warned.text  # the form keeps what was entered
    assert db_session.scalars(sa.select(ComputeJob)).all() == []

    confirmed = client.post(
        f"/projects/{project.id}/compute",
        data={**data, "confirm_transfer_cost": "on", "csrf_token": get_csrf_token(warned.text)},
        follow_redirects=False,
    )

    assert confirmed.status_code == 303
    job = db_session.scalars(sa.select(ComputeJob)).one()
    assert (job.data_in_gb, job.data_out_gb) == (100_000, None)


def test_a_bad_transfer_estimate_is_a_field_error(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "data_out_gb": "lots", "csrf_token": get_csrf_token(page.text)},
    )

    assert response.status_code == 422
    assert "Enter a whole number for data out of the machine." in response.text
    assert db_session.scalars(sa.select(ComputeJob)).all() == []


def test_the_job_page_shows_the_hosts_transfer_prices_and_charges(
    client: TestClient, login_as, project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member, data_in_gb=40)
    job.state = ComputeJobState.RUNNING
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=1,
            label="krater-job-t-1",
            provider_instance_id="321",
            state=ComputeInstanceState.RUNNING,
            provider_offer_id="1",
            gpu_name="RTX 3060",
            interruptible=True,
            gpu_microusd=55_000,
            disk_microusd=8_767,
            transfer_in_microusd_per_gb=3_906,
            transfer_out_microusd_per_gb=39_063,
            transfer_charged_microusd=1_234_000,
        )
    )
    db_session.flush()

    page = client.get(f"/projects/{project.id}/compute/{job.id}")

    assert "$3.91/TB in, $39.06/TB out" in page.text
    assert "$1.24 charged by Vast so far" in page.text
    assert "estimated 40 GB in, 0 GB out" in page.text


def _running_with_metrics(db_session, project, member, records: list[dict]) -> ComputeJob:
    from krater.compute import metrics

    job = _job(db_session, project, member)
    job.state = ComputeJobState.RUNNING
    row = ComputeInstance(
        job_id=job.id,
        attempt=1,
        label="krater-job-m-1",
        provider_instance_id=456,
        state=ComputeInstanceState.RUNNING,
        provider_offer_id="1",
        gpu_name="RTX 3060",
        interruptible=True,
        gpu_microusd=55_000,
        disk_microusd=8_767,
        created_at=datetime.now(UTC) - timedelta(days=1),  # Krater drops minutes from before a machine was rented
    )
    db_session.add(row)
    db_session.flush()
    if records:
        metrics.record(db_session, row, {"boot": "b", "records": records}, now=datetime.now(UTC))
    return job


def _minute(seq: int, age: float, **figures) -> dict:
    return {
        "seq": seq,
        "age_seconds": age,
        "seconds": 60,
        "cpu_cores": 2.0,
        "cpu_peak_cores": 6.0,
        "cpu_limit": 8,
        "cpu_throttled_seconds": 3.0,
        "mem_bytes": 3 << 30,
        "mem_peak_bytes": 4 << 30,
        "mem_limit_bytes": 16 << 30,
        "disk_used_bytes": 29 << 30,
        "disk_peak_bytes": 30 << 30,
        "disk_total_bytes": 32 << 30,
        "net_in_bps": 3 << 20,
        "net_in_peak_bps": 8 << 20,
        "net_out_bps": 1 << 20,
        "net_out_peak_bps": 2 << 20,
        "gpus": [
            {
                "vendor": "nvidia",
                "index": 0,
                "name": "NVIDIA RTX 3060",
                "util": 88,
                "util_peak": 99,
                "mem_bytes": 9 << 30,
                "mem_peak_bytes": 10 << 30,
                "mem_total_bytes": 12 << 30,
                "temp_c": 70,
                "temp_peak_c": 74,
                "power_w": 150,
                "power_peak_w": 170,
            }
        ],
        **figures,
    }


def test_the_job_page_shows_the_machines_use(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    minutes = [_minute(n, age=600 - n * 60) for n in range(1, 10)] + [_minute(10, 30, oom_kills=2)]
    job = _running_with_metrics(db_session, project, member, minutes)

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert 'id="machine-use"' in page
    assert "25%" in page and "2.0 of 8 cores, peak 75%; held back by its CPU limit for 3 s" in page
    assert "3.0 GB" in page and "peak 4.0 GB of 16.0 GB" in page
    assert "GPU 0</dt>" in page and "88%" in page and "NVIDIA RTX 3060" in page and "peak 99%" in page
    assert "9.0 GB of 12.0 GB, peak 10.0 GB" in page and "70 &deg;C (peak 74), 150 W (peak 170)" in page
    assert "peak 30.0 GB of 32.0 GB: nearly full" in page
    assert "4.0 MB/s" in page and "3.0 MB/s in, 1.0 MB/s out; peak 10.0 MB/s" in page
    assert "Killed for memory" in page and "processes since the machine started" in page
    assert page.count('class="chart chart--metric"') == 5  # CPU, memory, GPU use, GPU memory, network
    assert page.count('class="chart__band"') == 5
    assert f"/projects/{project.id}/compute/{job.id}/metrics.csv" in page


def test_the_page_says_how_much_of_the_network_was_krater_restoring_and_saving(
    client: TestClient, login_as, project, db_session, store
) -> None:
    member = login_as(MEMBER_SUB)
    sync = {"checkpoints": {"in_bytes": 0, "out_bytes": 60 << 20, "out_bps": 1 << 20, "out_peak_bps": 3 << 20}}
    minutes = [_minute(1, 90, sync=sync), _minute(2, 30, sync={})]
    job = _running_with_metrics(db_session, project, member, minutes)

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    # 4 MB/s for two minutes is 480 MB of network; 60 MB of it (12.5%) was saving checkpoints.
    assert "Restores and saves" in page and "12% of the network" in page and "checkpoints 60.0 MB" in page
    assert "Krater's restores and saves (network)" in page and 'class="chart__part"' in page


def test_a_machine_that_saved_nothing_has_no_restores_tile(
    client: TestClient, login_as, project, db_session, store
) -> None:
    member = login_as(MEMBER_SUB)
    job = _running_with_metrics(db_session, project, member, [_minute(1, 30)])

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert "Restores and saves" not in page and "chart__part" not in page


def test_a_cpu_only_machine_shows_no_gpu(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    job = _running_with_metrics(db_session, project, member, [_minute(n, age=300 - n * 60, gpus=[]) for n in (1, 2, 3)])

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert "25%" in page and "Memory" in page
    assert "GPU 0" not in page and "GPU use" not in page
    assert page.count('class="chart chart--metric"') == 3  # CPU, memory, network


def test_an_amd_gpu_is_named_as_such(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    amd = [{"vendor": "amd", "index": 0, "name": "AMD Instinct MI300X", "util": 61, "mem_total_bytes": 192 << 30}]
    job = _running_with_metrics(db_session, project, member, [_minute(1, 30, gpus=amd)])

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert "GPU 0 (AMD)" in page and "AMD Instinct MI300X" in page and "61%" in page


def test_only_an_ended_job_says_its_command_printed_nothing(
    client: TestClient, login_as, project, db_session, store
) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member)
    db_session.commit()

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text
    assert "Nothing yet." in page and "printed nothing" not in page

    job.state = ComputeJobState.SUCCEEDED
    db_session.commit()
    assert "the command printed nothing" in client.get(f"/projects/{project.id}/compute/{job.id}").text


def test_a_machine_without_figures_says_so(client: TestClient, login_as, project, db_session, store) -> None:
    member = login_as(MEMBER_SUB)
    job = _running_with_metrics(db_session, project, member, [])

    page = client.get(f"/projects/{project.id}/compute/{job.id}").text

    assert 'id="machine-use"' in page
    assert "No figures yet" in page
    assert "metrics.csv" not in page

    job.state = ComputeJobState.SUCCEEDED
    db_session.commit()
    page = client.get(f"/projects/{project.id}/compute/{job.id}").text
    assert "No figures yet" not in page and "it ended before its machine sent any" in page


def test_the_team_and_admins_download_the_machines_use_and_reviewers_dont(
    client: TestClient, login_as, project, db_session, store
) -> None:
    member = login_as(MEMBER_SUB)
    job = _running_with_metrics(db_session, project, member, [_minute(1, 90), _minute(2, 30)])
    url = f"/projects/{project.id}/compute/{job.id}/metrics.csv"

    team = client.get(url)
    login_as(ADMIN_SUB)
    admin = client.get(url)
    login_as(REVIEWER_SUB)
    reviewer = client.get(url)
    reviewer_page = client.get(f"/projects/{project.id}/compute/{job.id}").text
    login_as(OTHER_MEMBER_SUB)
    outsider = client.get(url)

    assert team.status_code == 200 and team.headers["content-type"].startswith("text/csv")
    assert team.text.splitlines()[0].startswith("sampled_at,instance_id,")
    assert len(team.text.splitlines()) == 3
    assert admin.status_code == 200
    assert reviewer.status_code == 403
    assert 'id="machine-use"' not in reviewer_page
    assert outsider.status_code == 404


def test_one_price_works_on_demand_too(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new")
    form = {k: v for k, v in FORM.items() if k not in ("target", "max", "interruptible")}

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**form, "order": "limit", "limit": "0.08", "csrf_token": get_csrf_token(page.text)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    job = db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)).one()
    assert (job.max_microusd, job.interruptible, job.on_outbid) == (80_000, False, ComputeOutbid.MOVE)


def test_the_form_warns_a_member_without_an_ssh_key(client: TestClient, login_as, project, db_session) -> None:
    from krater.services import ssh_keys

    member = login_as(MEMBER_SUB)
    url = f"/projects/{project.id}/compute/new"
    assert "You haven't added an SSH key yet" in client.get(url).text

    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl mia"
    ssh_keys.add_key(db_session, actor_for(member), name="", text=key)
    db_session.commit()
    assert "You haven't added an SSH key yet" not in client.get(url).text


def test_optional_settings_are_folded_until_one_is_used(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert '<details class="estimator__more">' in page

    again = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "data_in_gb": "lots", "csrf_token": get_csrf_token(page)},
    )
    assert '<details class="estimator__more" open>' in again.text


def test_the_project_page_points_at_compute_only_once_approved(client: TestClient, login_as, submitted_project) -> None:
    project = submitted_project(login_as(MEMBER_SUB))
    assert f"/projects/{project.id}/compute" not in client.get(f"/projects/{project.id}").text


@pytest.mark.parametrize("price", ["nan", "-1"])
def test_a_price_that_is_no_price_is_said_on_the_field(client: TestClient, login_as, project, price: str) -> None:
    login_as(MEMBER_SUB)
    token = get_csrf_token(client.get(f"/projects/{project.id}/compute/new").text)

    response = client.post(f"/projects/{project.id}/compute", data={**FORM, "target": price, "csrf_token": token})

    assert response.status_code == 422
    assert "Enter a price above zero" in response.text


def test_the_starter_job_says_so_when_storage_is_down(client: TestClient, login_as, project, monkeypatch) -> None:
    login_as(MEMBER_SUB)

    def down(*args, **kwargs):
        raise StorageUnavailableError("no answer")

    monkeypatch.setattr("krater.services.compute_inputs.ensure_starter", down)

    response = client.get(f"/projects/{project.id}/compute/new?starter=true", headers={"accept": "text/html"})

    assert response.status_code == 503
    assert "file storage didn&#39;t answer" in response.text


def test_the_form_opens_at_its_summary_once_its_filled_in(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    for step in ("What to run", "Machine", "Price", "Check and queue"):
        assert f'data-step="{step}"' in page
    assert 'data-start="last"' not in page
    assert 'data-start="last"' in client.get(f"/projects/{project.id}/compute/new?starter=1").text


def test_a_page_updates_by_itself_only_while_something_can_change(
    client: TestClient, login_as, project, db_session
) -> None:
    member = login_as(MEMBER_SUB)
    jobs = f"/projects/{project.id}/compute"
    script = "/static/js/live.js"
    assert script not in client.get(jobs).text  # no job yet
    job = _job(db_session, project, member)
    for path in (jobs, f"{jobs}/{job.id}"):
        html = client.get(path).text
        assert 'data-live="20"' in html and script in html
    assert "<title>train (queued) &middot; Krater</title>" in html

    job.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    for path in (jobs, f"{jobs}/{job.id}"):
        html = client.get(path).text
        assert "data-live-over" in html and script not in html and 'data-live="' not in html
    assert client.get(script).status_code == 200

    login_as(ADMIN_SUB)
    assert 'data-live="20"' in client.get("/admin/live").text


def test_a_form_that_came_back_with_errors_isnt_replaced(client: TestClient, login_as, project, db_session) -> None:
    _job(db_session, project, login_as(MEMBER_SUB))
    db_session.commit()
    jobs = f"/projects/{project.id}/compute"
    page = client.get(jobs).text
    form = {"csrf_token": get_csrf_token(page), "name": "a b", "value": "x"}
    wrong = client.post(f"{jobs}/secrets", data=form)
    assert wrong.status_code == 422 and "live.js" in page and "live.js" not in wrong.text
