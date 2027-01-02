"""`/admin/stats`, and the public count of accelerator hours."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from krater.models import ComputeInstance, ComputeInstanceState
from krater.web.routers import stats
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB
from tests.factories import compute_job
from tests.web.conftest import actor_for

PUBLIC = "/api/v1/stats/accelerator-hours"


@pytest.fixture(autouse=True)
def _count_anew():
    stats.public_total.clear()
    yield
    stats.public_total.clear()


@pytest.fixture
def ran(db_session, login_as, project):
    """Three hours on two GPUs of a partner's site, which ended an hour ago. Returns what runs one more hour."""
    member = actor_for(login_as(MEMBER_SUB))
    now = datetime.now(UTC)

    def run(hours: int) -> None:
        job = compute_job(db_session, project, member, num_gpus=2, queued_at=now, started_at=now)
        db_session.add(
            ComputeInstance(
                job_id=job.id,
                attempt=1,
                provider="partner",
                label=f"krater-{job.id.hex}",
                provider_machine_id="PTN-4821/m-1",
                state=ComputeInstanceState.DESTROYED,
                provider_offer_id="m",
                gpu_name="RTX 3090",
                interruptible=True,
                gpu_microusd=150_000,
                disk_microusd=0,
                run_seconds=hours * 3600,
                accrued_microusd=hours * 150_000,
                created_at=now - timedelta(hours=hours + 1),
                destroyed_at=now - timedelta(hours=1),
            )
        )
        db_session.flush()

    run(3)
    return run


def test_only_admins_open_the_page(client, login_as) -> None:
    assert client.get("/admin/stats", follow_redirects=False).status_code == 303
    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        assert client.get("/admin/stats").status_code == 403


@pytest.mark.parametrize("choice", ["7d", "30d", "90d", "12m", "all", "nonsense"])
def test_an_admin_reads_each_time_frame(client, login_as, project, ran, choice) -> None:
    login_as(ADMIN_SUB)

    page = client.get("/admin/stats", params={"range": choice})

    assert page.status_code == 200
    assert "6.0" in page.text and "RTX 3090" in page.text and "PTN-4821" in page.text
    assert f'href="/projects/{project.id}"' in page.text
    assert "chart__bar" in page.text


def test_an_empty_krater_has_a_page_too(client, login_as) -> None:
    login_as(ADMIN_SUB)

    for choice in ("30d", "all"):
        page = client.get("/admin/stats", params={"range": choice})
        assert page.status_code == 200 and "No machine ran in these days." in page.text


def test_dates_that_make_no_sense_are_said_so(client, login_as) -> None:
    login_as(ADMIN_SUB)

    page = client.get("/admin/stats", params={"range": "custom", "from": "2026-12-10", "to": "2026-12-01"})

    assert page.status_code == 200 and "The first day is after the last one." in page.text
    assert 'value="2026-12-10"' in page.text


def test_the_admin_page_links_to_it(client, login_as) -> None:
    login_as(ADMIN_SUB)

    assert 'href="/admin/stats"' in client.get("/admin").text


def test_anyone_reads_the_total_and_nothing_else(client, ran) -> None:
    client.cookies.clear()

    response = client.get(PUBLIC, headers={"Origin": "https://example.org"})

    assert response.status_code == 200
    assert response.json().keys() == {"accelerator_hours", "as_of"}
    assert response.json()["accelerator_hours"] == 6.0
    assert response.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in response.headers
    assert "set-cookie" not in response.headers


def test_the_total_is_kept_for_a_while(client, ran, monkeypatch) -> None:
    first = client.get(PUBLIC).json()
    ran(1)

    assert client.get(PUBLIC).json() == first

    monkeypatch.setattr(stats.public_total, "_until", 0.0)
    assert client.get(PUBLIC).json()["accelerator_hours"] == 8.0


@pytest.mark.parametrize(
    ("now", "before", "said"),
    [
        (112, 100, "12% more than before"),
        (50, 100, "50% less than before"),
        (5, 0, "none before"),
        (0, 0, "same as before"),
        (1001, 1000, "about the same as before"),
    ],
)
def test_a_change_in_words(now, before, said) -> None:
    assert stats.change_text(now, before) == said


@pytest.mark.parametrize(
    ("seconds", "said"),
    [(None, "None yet"), (1, "1 second"), (90, "2 minutes"), (3600, "1 hour"), (12_600, "3.5 hours")],
)
def test_a_span_in_words(seconds, said) -> None:
    assert stats.span_text(seconds) == said
