"""Hourly reconciliation of Krater Compute's spend estimate with what Vast actually charged.

Reads `GET /api/v0/charges/` for the days Krater's recent instances ran, sums each instance's charges (a row can span
several days and is rounded to $0.001, so only the instance's cumulative total is compared), and records the check
per project in `spend_reconciliations`. A destroyed instance takes Vast's figure; a live one takes it only when it is
higher, since charges for a running machine may lag, and a lower estimate would make the budget stop late. A
difference past the project's reconciliation alert threshold writes an `AuditEvent` for admins.

A corrected total becomes a new `vast_estimate` snapshot: a higher one goes to Quilt as `spend.recorded`, a lower
one (finished machines charged less than estimated) as `spend.corrected`. Charges for a machine whose create Vast
answered without confirming are counted against that create's job (found by label). Charges for any other instance
with Krater's label prefix are logged as an alert: something rented outside the scheduler.

Vast itemizes each charge (`gpu`, `disk`, `bwd` for data into the machine, `bwu` for data out). Every item is kept
per instance (`charged_items`, against Krater's own split in `est_*_microusd`). The transfer items are also summed,
and a job whose transfer has cost the project's transfer warning share of its budget (again at each further
multiple of it) gets an event on its page and a notice in the project's Slack channel.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import spend
from krater.config import Settings
from krater.models import (
    AuditEvent,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    Project,
    SpendReconciliation,
)
from krater.providers import ComputeProvider, pricing
from krater.providers.labels import owns
from krater.providers.money import usd_to_microusd
from krater.services import audit, budget, compute_settings
from krater.services.compute_jobs import AUDIT_TRANSFER_WARNING

logger = logging.getLogger(__name__)

AUDIT_RECONCILE_MISMATCH = "compute_reconcile_mismatch"
AUDIT_UNKNOWN_CHARGES = "compute_unknown_charges"
#: Charge items for data into and out of the machine (Vast's `bwd` and `bwu`).
TRANSFER_KINDS = frozenset({"transfer_in", "transfer_out"})
#: Instances destroyed longer ago than this are settled and no longer checked.
SETTLED_AFTER = timedelta(days=3)
#: Differences under a cent are Vast's $0.001 rounding, never worth an alert.
MIN_ALERT_MICROUSD = 10_000


@dataclass
class ReconcileResult:
    projects: int = 0
    alerts: int = 0
    unknown_sources: list[str] = field(default_factory=list)


def run(
    session: Session,
    client: ComputeProvider,
    settings: Settings,
    *,
    now: datetime,
    provider: str | None = None,
) -> ReconcileResult:
    """One reconciliation of `provider`'s machines (by default the first enabled provider) against `client`'s
    charges. Commits; run it under the scheduler's lock, since both write instance estimates."""
    result = ReconcileResult()
    # The provider's charges cover only its own machines.
    info = providers.info(provider) if provider is not None else providers.active(settings)
    name = info.name if info is not None else (provider or settings.compute_mode)
    title = info.title if info is not None else name
    ours = ComputeInstance.provider == name
    rows = list(
        session.scalars(
            sa.select(ComputeInstance).where(
                ours,
                ComputeInstance.provider_instance_id.is_not(None),
                sa.or_(ComputeInstance.destroyed_at.is_(None), ComputeInstance.destroyed_at >= now - SETTLED_AFTER),
            )
        )
    )
    since = min((row.created_at for row in rows), default=now - timedelta(days=1))
    day_start = since.replace(hour=0, minute=0, second=0, microsecond=0)
    charges = client.charges(day_start, now)

    actual_by_instance: dict[int, int] = {}
    transfer_by_instance: dict[int, int] = {}
    items_by_instance: dict[int, dict[str, int]] = {}
    labels: dict[int, str | None] = {}
    for charge in charges:
        if charge.instance_id is None:
            continue
        actual_by_instance[charge.instance_id] = actual_by_instance.get(charge.instance_id, 0) + usd_to_microusd(
            charge.amount
        )
        transfer_by_instance[charge.instance_id] = transfer_by_instance.get(charge.instance_id, 0) + sum(
            usd_to_microusd(item.amount) for item in charge.items if item.kind in TRANSFER_KINDS
        )
        items = items_by_instance.setdefault(charge.instance_id, {})
        for item in charge.items:
            items[item.type] = items.get(item.type, 0) + usd_to_microusd(item.amount)
        labels[charge.instance_id] = charge.label
    rows.extend(_adopt_unconfirmed(session, labels, ours, provider=title, now=now))

    known = set(
        session.scalars(
            sa.select(ComputeInstance.provider_instance_id).where(
                ours, ComputeInstance.provider_instance_id.is_not(None)
            )
        )
    )
    for instance_id, label in labels.items():
        if instance_id not in known and owns(label, settings.compute_label_prefix):
            result.unknown_sources.append(f"instance-{instance_id}")
    if result.unknown_sources:
        logger.warning(
            "krater.compute: Vast charged for Krater-labelled instances Krater never rented: %s", result.unknown_sources
        )
        already = set()
        for event in session.scalars(sa.select(AuditEvent).where(AuditEvent.action == AUDIT_UNKNOWN_CHARGES)):
            already.update(event.payload.get("sources", []))
        new_sources = [source for source in result.unknown_sources if source not in already]
        if new_sources:
            audit.record(session, None, AUDIT_UNKNOWN_CHARGES, payload={"sources": new_sources})

    by_project: dict[uuid.UUID, list[tuple[ComputeInstance, int, int]]] = {}
    for row in rows:
        charged = actual_by_instance.get(row.provider_instance_id)
        if charged is None:
            continue  # nothing charged yet (just created): keep the estimate
        estimate = row.accrued_microusd
        # The provider's own figures stay as charged; the budget's is the charge times the rental's multiplier, like
        # the estimate it replaces (`krater.providers.pricing`).
        actual = pricing.multiply_microusd(charged, row.price_multiplier_bp)
        row.charged_microusd = charged
        row.transfer_charged_microusd = transfer_by_instance.get(row.provider_instance_id, 0)
        row.charged_items = items_by_instance.get(row.provider_instance_id) or None
        row.charged_at = now
        if row.destroyed_at is None:
            # Live: Vast's charges may lag what is running now, so never correct downwards here (a lower
            # estimate would make the budget stop late). When Vast's figure is higher it covers up to now, and accrual
            # continues from here; otherwise the estimate stands and so does its accrual mark, or the time since
            # the last accrual would never be counted.
            if actual > estimate:
                row.accrued_microusd = actual
                row.accrued_until = now
        else:
            # Destroyed: nothing more will be charged, so Vast's figure is final.
            row.accrued_microusd = actual
        by_project.setdefault(row.job.project_id, []).append((row, estimate, actual))

    # Krater's sessions don't autoflush (krater.db), and the per-job sums below (spend, transfer) must see what this
    # pass just set. Without it they lagged a pass, an hour, unless a mismatch audit happened to flush first: found
    # on the 2026-11-06 paid round, where a transfer warning came an hour late.
    session.flush()
    for project_id, items in by_project.items():
        project = session.get(Project, project_id)
        estimate_total = sum(estimate for _, estimate, _ in items)
        actual_total = sum(actual for _, _, actual in items)
        policy = compute_settings.effective_policy(session, project)
        difference = abs(actual_total - estimate_total)
        alerted = difference >= MIN_ALERT_MICROUSD and difference * 100 > policy.reconcile_alert_percent * max(
            estimate_total, 1
        )
        session.add(
            SpendReconciliation(
                project_id=project_id,
                checked_at=now,
                instance_count=len(items),
                estimate_microusd=estimate_total,
                actual_microusd=actual_total,
                alerted=alerted,
                details=[
                    {
                        "provider_instance_id": row.provider_instance_id,
                        "estimate_microusd": estimate,
                        "actual_microusd": actual,
                    }
                    for row, estimate, actual in items
                ],
            )
        )
        if alerted:
            result.alerts += 1
            audit.record(
                session,
                None,
                AUDIT_RECONCILE_MISMATCH,
                project=project,
                payload={
                    "estimate_microusd": estimate_total,
                    "actual_microusd": actual_total,
                    "threshold_percent": policy.reconcile_alert_percent,
                },
            )
        _resum_jobs(session, {row.job_id for row, _, _ in items})
        _warn_transfer(session, project, {row.job_id for row, _, _ in items}, policy, now=now)
        result.projects += 1

    session.flush()
    spend.record_snapshots(session, set(by_project), now=now, allow_lower=True)
    session.commit()
    return result


def _adopt_unconfirmed(
    session: Session, labels: dict[str, str | None], ours: sa.ColumnElement[bool], *, provider: str, now: datetime
) -> list[ComputeInstance]:
    """Give charges for a machine Vast rented although it answered the create without confirming (staging,
    2026-10-11) to that create's row, found by its unique label, so they count against its job. The row stays
    `create_failed`, so the scheduler's sweep still destroys the machine if it's somehow still there."""
    by_label = {label: instance_id for instance_id, label in labels.items() if label}
    if not by_label:
        return []
    rows = list(
        session.scalars(
            sa.select(ComputeInstance).where(
                ours,
                ComputeInstance.provider_instance_id.is_(None),
                ComputeInstance.state == ComputeInstanceState.CREATE_FAILED,
                ComputeInstance.label.in_(list(by_label)),
            )
        )
    )
    for row in rows:
        row.provider_instance_id = by_label[row.label]
        row.destroyed_at = row.destroyed_at or now
        session.add(
            ComputeEvent(
                job_id=row.job_id,
                instance_id=row.id,
                kind="charges_found",
                message=(
                    f"{provider} charged for instance {row.provider_instance_id} from a create it didn't "
                    "confirm; "
                    "counted here."
                ),
                payload={"provider_instance_id": row.provider_instance_id},
                at=now,
            )
        )
        logger.warning(
            "krater.compute: charges for %s found by label %s; counted against its job",
            row.provider_instance_id,
            row.label,
        )
    session.flush()
    return rows


def _warn_transfer(
    session: Session,
    project: Project,
    job_ids: set[uuid.UUID],
    policy: compute_settings.ComputePolicy,
    *,
    now: datetime,
) -> None:
    """Warn about each job whose data transfer has now cost the policy's share of the budget, or a further multiple
    of it since its last warning (10%, then 20%, ...): an event on the job and a Slack notice for its team."""
    ceiling = budget.ceiling_cents(session, project)
    if ceiling <= 0:
        return
    totals = session.execute(
        sa.select(ComputeInstance.job_id, sa.func.sum(ComputeInstance.transfer_charged_microusd))
        .where(ComputeInstance.job_id.in_(job_ids))
        .group_by(ComputeInstance.job_id)
    )
    for job_id, total in totals:
        transfer_cents = math.ceil(int(total or 0) / spend.MICROUSD_PER_CENT)
        percent = transfer_cents * 100 / ceiling
        level = int(percent // policy.transfer_warn_percent)
        if level < 1:
            continue
        job = session.get(ComputeJob, job_id)
        warned = session.scalars(
            sa.select(ComputeEvent.payload).where(
                ComputeEvent.job_id == job_id, ComputeEvent.kind == "transfer_warning"
            )
        )
        if any((payload or {}).get("level", 0) >= level for payload in warned):
            continue
        shown = math.floor(percent)
        message = (
            f"Data transfer has cost ${transfer_cents / 100:,.2f} so far, {shown}% of the project's "
            f"${ceiling / 100:,.2f} budget. Vast bills it per GB on top of the hourly price."
        )
        payload = {
            "level": level,
            "transfer_cents": transfer_cents,
            "budget_cents": ceiling,
            "percent": shown,
        }
        session.add(ComputeEvent(job_id=job_id, kind="transfer_warning", message=message, payload=payload, at=now))
        audit.record(
            session,
            None,
            AUDIT_TRANSFER_WARNING,
            project=project,
            payload={**payload, "job_id": str(job_id), "job_name": job.name, "owner_id": str(job.submitter_id)},
        )


def _resum_jobs(session: Session, job_ids: set[uuid.UUID]) -> None:
    totals = session.execute(
        sa.select(ComputeInstance.job_id, sa.func.sum(ComputeInstance.accrued_microusd))
        .where(ComputeInstance.job_id.in_(job_ids))
        .group_by(ComputeInstance.job_id)
    )
    for job_id, total in totals:
        session.get(ComputeJob, job_id).spend_cents = math.ceil(int(total or 0) / spend.MICROUSD_PER_CENT)
