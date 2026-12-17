"""Test data: a complete application, so tests about something else can create projects that submit."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from krater.models import GpuPrice, Project, ProjectStatus, ReviewDecision, ReviewSource
from krater.services import projects
from krater.services.actor import Actor


def estimate(total_cents: int = 1_000, *, name: str = "RTX4090", hours: float = 10.0) -> dict:
    """A stored estimate, shaped like `BudgetEstimate.as_dict()`."""
    return {
        "rate_source": "krater_samples",
        "spot_unavailable": False,
        "market_rate_cents": None,
        "accelerator_name": name,
        "accelerator_count": 1,
        "hours": hours,
        "basis": "spot",
        "margin_percent": 0,
        "rate_cents": round(total_cents / hours),
        "subtotal_cents": total_cents,
        "margin_cents": 0,
        "total_cents": total_cents,
        "refreshed_at": "2026-10-11T00:00:00+00:00",
    }


#: Every answer the application needs besides the title, write-up and requested budget.
APPLICATION = {
    "summary": "A small rover that maps caves.",
    "experience": "I build robots.",
    "affiliation": "none",
    "compute_use": "Training a mapping model.",
    "training_data": "Cave scans we took ourselves.",
    "criteria_read": True,
    "budget_estimate": estimate(),
    "full_budget_cents": 10_000,
    "full_budget_estimate": estimate(10_000, hours=100.0),
}


def new_project(session: Session, actor: Actor, **fields) -> Project:
    """`projects.create_project` with a complete application; `fields` override any answer."""
    return projects.create_project(session, actor, **{**APPLICATION, **fields})


def draft_project(session: Session, actor: Actor, **fields) -> Project:
    """A draft that can be submitted: `new_project` with a title, a write-up and a requested budget."""
    return new_project(
        session, actor, **{"title": "Rover", "write_up": "A rover.", "budget_requested_cents": 1_000, **fields}
    )


def submitted_project(session: Session, actor: Actor, **fields) -> Project:
    """`draft_project`, submitted for review."""
    return projects.submit(session, actor, project=draft_project(session, actor, **fields), criteria_read=True)


def approved_project(session: Session, weave, reviewer: Actor, actor: Actor, **fields) -> Project:
    """`submitted_project`, approved by `reviewer`."""
    project = submitted_project(session, actor, **fields)
    projects.record_review(
        session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    session.refresh(project)
    assert project.status is ProjectStatus.APPROVED
    return project


def gpu_price(session: Session, name: str = "A100", *, median_cents: int = 100) -> GpuPrice:
    """A priced GPU, as the catalog refresh stores it."""
    price = GpuPrice(
        accelerator_name=name,
        accelerator_count=1,
        vram_gib=40.0,
        vcpus_typical=32.0,
        memory_gib_typical=128.0,
        on_demand_min_cents=median_cents,
        on_demand_median_cents=median_cents,
        spot_min_cents=None,
        offer_count=2,
        refreshed_at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    session.add(price)
    session.flush()
    return price
