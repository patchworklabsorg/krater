"""Who pays for a provider's machines (`ProviderInfo.funding`, docs/SPEC.md "Budgets"): cash spend is all Quilt hears
of, credits spend counts against the budget but stays out of Quilt's figures, and a provider that bills nothing
accrues and holds nothing and is rationed by its limit on one project's jobs at once."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater import providers
from krater.compute import spend
from krater.config import get_settings
from krater.models import ComputeJobState, QuiltOutbox, SpendSnapshot, SpendSource
from krater.providers.testing import FakeCloud, register_fake_cloud
from krater.services import budget, provider_settings
from krater.services.errors import ValidationFailed
from tests.compute.test_scheduler import NOW, _instance
from tests.compute.test_several_providers import _cloud_running, _on_cloud, _on_vast, _run


def _with_cloud(monkeypatch, funding: str) -> FakeCloud:
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    register_fake_cloud(funding=funding, charges=True)
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    return FakeCloud()


@pytest.fixture
def credits_cloud(monkeypatch) -> FakeCloud:
    return _with_cloud(monkeypatch, "credits")


@pytest.fixture
def free_cloud(monkeypatch) -> FakeCloud:
    return _with_cloud(monkeypatch, "free")


def _spend_events(db_session, project) -> list[QuiltOutbox]:
    return list(
        db_session.scalars(
            sa.select(QuiltOutbox)
            .where(
                QuiltOutbox.external_id == str(project.id),
                QuiltOutbox.type.in_(("spend.recorded", "spend.corrected")),
            )
            .order_by(QuiltOutbox.seq)
        )
    )


def _latest(db_session, project) -> SpendSnapshot:
    return budget.latest_snapshot(db_session, project)


def _two_machines(db_session, member, project, client, cloud, *, vast_microusd, cloud_microusd):  # noqa: F811
    on_vast = _on_vast(db_session, member, project)
    on_cloud = _on_cloud(db_session, member, project)
    _run(db_session, client, cloud)
    vast_row, cloud_row = _instance(db_session, on_vast), _instance(db_session, on_cloud)
    vast_row.accrued_microusd, cloud_row.accrued_microusd = vast_microusd, cloud_microusd
    db_session.flush()
    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=1))
    return vast_row, cloud_row


# -- Cash and credits -------------------------------------------------------------------------------------------


def test_the_budget_counts_both_and_quilt_only_cash(db_session, member, project, client, fake, credits_cloud) -> None:  # noqa: F811
    _two_machines(db_session, member, project, client, credits_cloud, vast_microusd=30_000, cloud_microusd=50_000)

    snapshot = _latest(db_session, project)
    assert snapshot.estimated_spend_cents == 8 and snapshot.cash_spend_cents == 3 and snapshot.cash_cents == 3
    # The ceiling, the alerts and the hard stop read the total.
    assert budget.latest_spend_cents(db_session, project) == 8
    events = _spend_events(db_session, project)
    assert [(e.type, e.payload["spent_cents_total"]) for e in events] == [("spend.recorded", 3)]


def test_a_correction_on_a_credits_machine_tells_quilt_nothing(
    db_session, member, project, client, fake, credits_cloud
) -> None:  # noqa: F811
    _, cloud_row = _two_machines(
        db_session, member, project, client, credits_cloud, vast_microusd=30_000, cloud_microusd=50_000
    )
    cloud_row.accrued_microusd = 20_000  # its final charges came in lower
    db_session.flush()

    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=2), allow_lower=True)

    assert _latest(db_session, project).estimated_spend_cents == 5
    assert budget.latest_spend_cents(db_session, project) == 5  # the budget gets it back
    assert [e.payload["spent_cents_total"] for e in _spend_events(db_session, project)] == [3]


def test_cash_moving_under_an_unchanged_total_still_reaches_quilt(
    db_session, member, project, client, fake, credits_cloud
) -> None:  # noqa: F811
    vast_row, cloud_row = _two_machines(
        db_session, member, project, client, credits_cloud, vast_microusd=30_000, cloud_microusd=50_000
    )
    vast_row.accrued_microusd, cloud_row.accrued_microusd = 50_000, 30_000
    db_session.flush()

    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=2))

    snapshot = _latest(db_session, project)
    assert snapshot.estimated_spend_cents == 8 and snapshot.cash_cents == 5
    assert [e.payload["spent_cents_total"] for e in _spend_events(db_session, project)] == [3, 5]


def test_with_only_cash_the_snapshot_keeps_no_cash_figure(db_session, member, project, client, fake) -> None:  # noqa: F811
    from tests.compute.test_scheduler import _pass, _submit

    job = _submit(db_session, member, project)
    _pass(db_session, client)
    _instance(db_session, job).accrued_microusd = 40_000
    db_session.flush()

    spend.record_snapshots(db_session, {project.id}, now=NOW + timedelta(minutes=1))

    snapshot = _latest(db_session, project)
    assert snapshot.estimated_spend_cents == 4 and snapshot.cash_spend_cents is None and snapshot.cash_cents == 4
    assert snapshot.source is SpendSource.VAST_ESTIMATE


def test_an_unregistered_providers_spend_counts_as_cash(db_session, member, project, client, fake) -> None:  # noqa: F811
    from tests.compute.test_scheduler import _pass, _submit

    job = _submit(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    row.provider, row.accrued_microusd = "gone-provider", 40_000
    db_session.flush()

    assert spend.project_cash_spend_cents(db_session, project) == 4


def test_funding_must_be_a_known_kind() -> None:
    with pytest.raises(ValueError, match="funding must be one of"):
        register_fake_cloud(name="odd", funding="barter")


# -- A provider that bills nothing ------------------------------------------------------------------------------


def test_a_free_provider_accrues_and_holds_nothing(db_session, member, project, client, fake, free_cloud) -> None:  # noqa: F811
    job = _on_cloud(db_session, member, project)
    _run(db_session, client, free_cloud)
    row = _cloud_running(db_session, free_cloud, job, NOW)
    before = db_session.scalar(sa.select(sa.func.count()).select_from(SpendSnapshot))

    _run(db_session, client, free_cloud, NOW + timedelta(minutes=30))
    _run(db_session, client, free_cloud, NOW + timedelta(minutes=90))

    assert (row.gpu_microusd, row.disk_microusd) == (0, 0)
    assert (row.transfer_in_microusd_per_gb, row.transfer_out_microusd_per_gb) == (0, 0)
    assert row.accrued_microusd == 0 and job.hold_cents == 0 and job.spend_cents == 0
    assert db_session.scalar(sa.select(sa.func.count()).select_from(SpendSnapshot)) == before


def test_a_free_provider_starts_with_no_budget_left_and_isnt_stopped_by_it(
    db_session, member, project, client, fake, free_cloud
) -> None:  # noqa: F811
    db_session.add(
        SpendSnapshot(
            project_id=project.id,
            estimated_spend_cents=budget.ceiling_cents(db_session, project),
            source=SpendSource.VAST_ESTIMATE,
            taken_at=NOW - timedelta(hours=1),
        )
    )
    db_session.flush()
    on_cloud = _on_cloud(db_session, member, project)

    _run(db_session, client, free_cloud)
    assert on_cloud.state is ComputeJobState.STARTING

    _cloud_running(db_session, free_cloud, on_cloud, NOW)
    _run(db_session, client, free_cloud, NOW + timedelta(minutes=1))
    assert on_cloud.state is not ComputeJobState.FAILED
    assert _instance(db_session, on_cloud).is_live


def test_a_free_providers_limit_on_jobs_at_once_gates_the_start(
    db_session, admin, member, project, client, fake, free_cloud
) -> None:  # noqa: F811
    provider_settings.update(
        db_session,
        admin,
        "cloud",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        reason="Ration it",
        max_concurrent_per_project=1,
    )
    first = _on_cloud(db_session, member, project)
    second = _on_cloud(db_session, member, project, name="second")

    _run(db_session, client, free_cloud)

    assert first.state is ComputeJobState.STARTING
    assert second.state is ComputeJobState.QUEUED
    assert second.state_reason == (
        "Waiting: the project has 1 job on Fake Cloud at once, its limit there. It starts when one of them ends."
    )
    assert len(free_cloud.queries) == 1  # the gated job searched nothing


def test_the_limit_on_jobs_at_once_is_checked_and_audited(db_session, admin) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.update(
            db_session,
            admin,
            "vast",
            price_multiplier_bp=10_000,
            transfer_cap_microusd_per_gb=None,
            reason="r",
            max_concurrent_per_project=0,
        )
    assert "max_concurrent" in refused.value.errors

    provider_settings.update(
        db_session,
        admin,
        "vast",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        reason="r",
        max_concurrent_per_project=3,
    )
    assert provider_settings.get(db_session, "vast").max_concurrent_per_project == 3
    # Left out, it stays as it is.
    provider_settings.update(
        db_session, admin, "vast", price_multiplier_bp=10_000, transfer_cap_microusd_per_gb=35_000, reason="r"
    )
    assert provider_settings.get(db_session, "vast").max_concurrent_per_project == 3
