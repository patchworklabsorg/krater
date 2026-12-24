"""Clusters and small jobs on a site where everything goes wrong by chance (`tests.compute.cluster_sim`)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from krater.compute import clusters
from krater.models import BudgetEntryKind, ComputeProviderSettings
from krater.services import budget, provider_settings
from tests.compute.cluster_sim import Sim
from tests.compute.conftest import _approved
from tests.compute.test_partner_provider import partner

__all__ = ["partner"]


def _seeds() -> range:
    first, _, last = os.environ.get("KRATER_SIM_SEEDS", "1-2").partition("-")
    return range(int(first), int(last or first) + 1)


@pytest.mark.parametrize("seed", _seeds())
def test_whatever_goes_wrong_every_job_ends(
    db_session, admin, member, project, other_project, weave, partner, monkeypatch, seed
) -> None:
    monkeypatch.setattr(clusters, "REPLACE_LIMIT", timedelta(minutes=20))
    third = _approved(db_session, member, admin, weave, "A Third")
    for each in (other_project, third):
        provider_settings.set_allowed(db_session, admin, each, ["partner"], reason="Pilot project.")
    # The third one can pay for little: it runs out of budget.
    budget.add_entry(
        db_session,
        project=third,
        kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
        amount_cents=-9_900,
        actor=admin,
        reason="Little.",
    )
    db_session.add(ComputeProviderSettings(provider="partner", max_cluster_machines=16))
    db_session.commit()

    def session() -> Session:
        return Session(
            bind=db_session.get_bind(),
            autoflush=False,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

    sim = Sim(
        seed,
        session,
        {"admin": admin, "member": member},
        [project.id, other_project.id, third.id],
        datetime(2026, 10, 11, 7, 0, tzinfo=UTC),
    )
    sim.play(int(os.environ.get("KRATER_SIM_STEPS", "90")))
    sim.finish()
