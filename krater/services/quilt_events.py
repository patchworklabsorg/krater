"""What Krater tells Quilt: the mapping from Krater's projects, ledger and spend to Quilt's patch API events.

Quilt keeps a thin record of each submission and a ledger of approved budget that is not spent yet (see
`docs/quilt-integration.md` and Quilt's `docs/patch-api.md`). This module writes those events to the
`quilt_outbox` table, in the caller's transaction, so an event exists exactly when the change it reports
commits. `krater.quilt.sender` sends them later.

`sync_project` is the one entry point. It compares the project with what the outbox already says about it
and adds only the difference:

- the first submission of a proposal -> `submission.created`;
- a change of title, status, requested amount or link -> `submission.updated`, with the changed fields;
- each `BudgetEntry` not yet reported -> `budget.committed` (a positive amount) or `budget.released` (a
  negative one), in ledger order;
- a higher latest `SpendSnapshot` -> `spend.recorded`, with the cumulative total; a lower one (only Krater
  Compute's reconciliation with Vast's charges lowers a total) -> `spend.corrected`, with a reason;
- a project that may run only on providers Patchwork pays no cash for (partner compute, a cloud's credits) ->
  `budget.released` of all that Quilt has committed, as Quilt puts cash aside for a commitment. If an admin lets it
  use a cash provider later -> `budget.committed` of what is left of its budget;
- spend without cash of a project that may use both kinds -> `budget.released`, in steps of 1% of its budget
  and at least $1.

Because it is a diff, calling it again changes nothing, and the backfill (`backfill_all`) is the same
function run over every project. Event ids are uuid5 values from the source rows, so the backfill and the
live path agree on them.

The external id of a submission is the Krater `Project.id`: it stays the same through resubmissions,
amendments and the completion review.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater import providers
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    BudgetEntry,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    Project,
    ProjectComputeSettings,
    ProjectRevision,
    ProjectStatus,
    QuiltOutbox,
    QuiltOutboxState,
    RevisionKind,
    RevisionOutcome,
    SpendSnapshot,
    User,
)
from krater.services import audit, budget
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed

logger = logging.getLogger(__name__)

SUBMISSION_CREATED = "submission.created"
SUBMISSION_UPDATED = "submission.updated"
BUDGET_COMMITTED = "budget.committed"
BUDGET_RELEASED = "budget.released"
SPEND_RECORDED = "spend.recorded"
SPEND_CORRECTED = "spend.corrected"

#: Why a total went down. Only reconciliation with Vast's final charges lowers one (`krater.compute.reconcile`).
SPEND_CORRECTION_REASON = "Reconciled with the compute provider's charges for machines that have finished."

#: The least that is committed or released for spend without cash while a project is open: spend moves each minute, and
#: an event for each cent would fill Quilt's ledger. A release also waits for 1% of the budget, so that a project sends
#: about 100 of them at most. A closed project's rest is released whatever it is.
SPENT_MIN_CENTS = 100

_CLOSED = (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN)

#: The audit event of `provider_settings.set_allowed`, which imports this module.
AUDIT_PROVIDERS_CHANGED = "compute_project_providers_changed"

#: The namespace of every Krater event id. Never change it: Quilt matches retries and the backfill by id.
EVENT_ID_NAMESPACE = uuid.UUID("6f1d2c1e-4b7a-5f0e-9c3d-2a8b7e6f5d40")

#: The fields of a submission that `submission.updated` can change.
_SUBMISSION_FIELDS = ("title", "status", "requested_cents", "url")


def event_id(*parts: object) -> uuid.UUID:
    """A stable event id from the source of the event (for example `"budget", entry.id`)."""
    return uuid.uuid5(EVENT_ID_NAMESPACE, ":".join(str(part) for part in parts))


def project_url(project: Project) -> str:
    """The link Quilt shows for the submission: the project's page in Krater."""
    return f"{get_settings().base_url.rstrip('/')}/projects/{project.id}"


@dataclass
class _Replay:
    """What Quilt knows about one submission, if it applied every outbox row so far (in `seq` order)."""

    created: bool = False
    fields: dict | None = None
    updated_count: int = 0
    remaining_cents: int = 0  # Quilt's remaining commitment: committed - released - spend drawdown
    spend_high_cents: int = 0  # Quilt's spend total: the highest recorded, or the last corrected
    overspend_cents: int = 0  # spend above the commitment; Quilt's next commitment covers it first
    reported_ids: frozenset[uuid.UUID] = frozenset()


def _replay(session: Session, external_id: str) -> _Replay:
    """Fold the outbox rows of `external_id` into what Quilt will know once it has them all.

    Rows that will never reach Quilt (`failed`, `skipped`) don't count toward Quilt's numbers, but they
    still mark their source as reported, so a skipped release is never sent later out of order.
    """
    replay = _Replay(fields={})
    reported: set[uuid.UUID] = set()
    rows = session.scalars(
        sa.select(QuiltOutbox).where(QuiltOutbox.external_id == external_id).order_by(QuiltOutbox.seq)
    )
    for row in rows:
        reported.add(row.id)
        if row.type == SUBMISSION_UPDATED:
            replay.updated_count += 1
        if row.state in (QuiltOutboxState.FAILED, QuiltOutboxState.SKIPPED):
            if row.type == SUBMISSION_CREATED:
                replay.created = True
            continue
        data = row.payload
        if row.type == SUBMISSION_CREATED:
            replay.created = True
            replay.fields = {field: data.get(field) for field in _SUBMISSION_FIELDS}
        elif row.type == SUBMISSION_UPDATED:
            replay.fields.update({field: data[field] for field in _SUBMISSION_FIELDS if field in data})
        elif row.type == BUDGET_COMMITTED:
            covered = min(data["amount_cents"], replay.overspend_cents)
            replay.remaining_cents += data["amount_cents"] - covered
            replay.overspend_cents -= covered
        elif row.type == BUDGET_RELEASED:
            replay.remaining_cents -= data["amount_cents"]
        elif row.type == SPEND_RECORDED:
            total = data["spent_cents_total"]
            increase = total - replay.spend_high_cents
            if increase > 0:
                drawdown = min(increase, replay.remaining_cents)
                replay.remaining_cents -= drawdown
                replay.overspend_cents += increase - drawdown
                replay.spend_high_cents = total
        elif row.type == SPEND_CORRECTED:
            # Quilt's rules (its docs/patch-api.md): up is like `spend.recorded`; down by D takes D off the overspend
            # first, and gives the rest back to the remaining commitment.
            total = data["spent_cents_total"]
            change = total - replay.spend_high_cents
            if change > 0:
                drawdown = min(change, replay.remaining_cents)
                replay.remaining_cents -= drawdown
                replay.overspend_cents += change - drawdown
            elif change < 0:
                cut = -change
                from_overspend = min(cut, replay.overspend_cents)
                replay.overspend_cents -= from_overspend
                replay.remaining_cents += cut - from_overspend
            replay.spend_high_cents = total
    replay.reported_ids = frozenset(reported)
    return replay


def _enqueue(
    session: Session,
    *,
    event_uuid: uuid.UUID,
    type: str,
    external_id: str,
    data: dict,
    occurred_at: datetime,
    state: QuiltOutboxState = QuiltOutboxState.PENDING,
    note: str | None = None,
) -> None:
    """Insert one outbox row. A row with the same id already there is left as it is."""
    session.flush()
    session.execute(
        insert(QuiltOutbox)
        .values(
            id=event_uuid,
            type=type,
            external_id=external_id,
            payload=data,
            occurred_at=occurred_at,
            state=state,
            last_error=note,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )


def _submitted_revisions(session: Session, project: Project) -> list[ProjectRevision]:
    return list(
        session.scalars(
            sa.select(ProjectRevision)
            .where(ProjectRevision.project_id == project.id, ProjectRevision.submitted_at.is_not(None))
            .order_by(ProjectRevision.number)
        )
    )


def _requested_cents(project: Project, submitted: list[ProjectRevision]) -> int:
    """The budget the submitter asks for now.

    A proposal or amendment still under review wins. Otherwise the approved revision's amount (so a
    rejected amendment shows the budget that still stands), else the newest proposal's amount.
    """
    requests = [rev for rev in submitted if rev.kind is not RevisionKind.COMPLETION]
    pending = [rev for rev in requests if rev.outcome is RevisionOutcome.PENDING]
    if pending:
        return pending[-1].budget_requested_cents
    approved = next((rev for rev in requests if rev.id == project.approved_revision_id), None)
    if approved is not None:
        return approved.budget_requested_cents
    return requests[-1].budget_requested_cents


def _submission_fields(project: Project, submitted: list[ProjectRevision]) -> dict:
    return {
        "title": project.title,
        "status": project.status.value,
        "requested_cents": _requested_cents(project, submitted),
        "url": project_url(project),
    }


def sync_project(session: Session, project: Project) -> None:
    """Add to the outbox every event Quilt hasn't been given yet about `project`. Flushes, doesn't commit.

    Call it after any change to a project's status, title, budget ledger or spend, in the same
    transaction. It takes the project's row lock (callers in `krater.services.projects` hold it already),
    so two transactions never diff against the same outbox state. A project that was never submitted
    gives nothing: Quilt only hears about submissions.
    """
    session.flush()
    session.execute(sa.select(Project.id).where(Project.id == project.id).with_for_update())

    submitted = _submitted_revisions(session, project)
    proposals = [rev for rev in submitted if rev.kind is RevisionKind.PROPOSAL]
    if not proposals:
        return

    external_id = str(project.id)
    replay = _replay(session, external_id)
    now = datetime.now(UTC)
    fields = _submission_fields(project, submitted)

    if not replay.created:
        submitted_at = proposals[0].submitted_at
        applicant_sub = session.scalar(sa.select(User.weave_sub).where(User.id == project.submitter_id))
        _enqueue(
            session,
            event_uuid=event_id(SUBMISSION_CREATED, project.id),
            type=SUBMISSION_CREATED,
            external_id=external_id,
            data={
                "external_id": external_id,
                "applicant_sub": applicant_sub,
                **fields,
                "submitted_at": submitted_at.astimezone(UTC).isoformat(),
            },
            occurred_at=submitted_at,
        )
    else:
        changed = {field: value for field, value in fields.items() if replay.fields.get(field) != value}
        if changed:
            _enqueue(
                session,
                event_uuid=event_id(SUBMISSION_UPDATED, project.id, replay.updated_count),
                type=SUBMISSION_UPDATED,
                external_id=external_id,
                data={"external_id": external_id, **changed},
                occurred_at=now,
            )

    remaining = replay.remaining_cents
    entries = session.execute(
        sa.select(BudgetEntry, User.weave_sub)
        .join(User, User.id == BudgetEntry.actor_id)
        .where(BudgetEntry.project_id == project.id)
        # Ledger order. Rows of one transaction share `created_at` (Postgres `now()`); put additions first,
        # so a release never comes before the commitment it releases.
        .order_by(BudgetEntry.created_at, BudgetEntry.amount_cents.desc(), BudgetEntry.id)
    ).all()
    for entry, actor_sub in entries:
        entry_event_id = event_id("budget", entry.id)
        if entry_event_id in replay.reported_ids:
            continue
        remaining = _enqueue_budget_entry(
            session, entry, event_uuid=entry_event_id, actor_sub=actor_sub, external_id=external_id, remaining=remaining
        )

    spend = session.scalars(
        sa.select(SpendSnapshot)
        .where(SpendSnapshot.project_id == project.id)
        .order_by(SpendSnapshot.taken_at.desc())
        .limit(1)
    ).first()
    # Quilt hears only cash spend (`SpendSnapshot.cash_cents`): a cloud's credits count against the budget but aren't
    # Patchwork's money. Compared with Quilt's total: `spend.recorded` can only raise it, `spend.corrected` (with a
    # reason) lowers it.
    if spend is not None and spend.cash_cents > replay.spend_high_cents:
        _enqueue(
            session,
            event_uuid=event_id("spend", spend.id),
            type=SPEND_RECORDED,
            external_id=external_id,
            data={"external_id": external_id, "spent_cents_total": spend.cash_cents},
            occurred_at=spend.taken_at,
        )
    elif spend is not None and spend.cash_cents < replay.spend_high_cents:
        _enqueue(
            session,
            event_uuid=event_id("spend", spend.id),
            type=SPEND_CORRECTED,
            external_id=external_id,
            data={
                "external_id": external_id,
                "spent_cents_total": spend.cash_cents,
                "reason": SPEND_CORRECTION_REASON,
            },
            occurred_at=spend.taken_at,
        )
    _sync_cash_commitment(session, project, external_id=external_id, now=now)
    session.flush()


def providers_chosen() -> sa.Exists:
    """For a query on `Project`: somebody chose its providers. An empty list is then an admin's decision that it runs
    nothing; without this it is an approval that chose nothing (`provider_settings.start_without_choice`)."""
    return sa.exists().where(AuditEvent.project_id == Project.id, AuditEvent.action == AUDIT_PROVIDERS_CHANGED)


def needs_no_cash(session: Session, project: Project) -> bool:
    """Whether `project`'s budget can't become cash spend: an admin limits its jobs to providers that Patchwork pays no
    cash for (`ProjectComputeSettings.allowed_providers`, `providers.not_cash`), and none of its earlier jobs or
    machines is left on a cash provider. Jobs queued before the change keep their provider. While nobody has chosen
    after an approval, a cash provider may still come, so the money stays set aside."""
    allowed = session.scalar(
        sa.select(ProjectComputeSettings.allowed_providers).where(ProjectComputeSettings.project_id == project.id)
    )
    not_cash = providers.not_cash()
    if allowed is None or not set(allowed) <= set(not_cash):
        return False
    if not allowed and not session.scalar(sa.select(providers_chosen()).where(Project.id == project.id)):
        return False
    cash_job = sa.exists().where(
        ComputeJob.project_id == project.id,
        ComputeJob.provider.not_in(not_cash),
        ComputeJob.state.not_in((ComputeJobState.SUCCEEDED, ComputeJobState.FAILED, ComputeJobState.CANCELLED)),
    )
    cash_machine = sa.exists().where(
        ComputeInstance.job_id == ComputeJob.id,
        ComputeJob.project_id == project.id,
        ComputeInstance.provider.not_in(not_cash),
        ComputeInstance.state.not_in((ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED)),
    )
    return not session.scalar(sa.select(sa.or_(cash_job, cash_machine)))


def sync_limited_projects(session: Session) -> None:
    """`sync_project` for each open project whose providers an admin limited: nothing else syncs one when its last cash
    job ends without new spend, or when it runs nothing. Commits after each, so no lock is held for long."""
    ids = session.scalars(
        sa.select(Project.id)
        .join(ProjectComputeSettings, ProjectComputeSettings.project_id == Project.id)
        .where(
            ProjectComputeSettings.allowed_providers.is_not(None),
            Project.status.not_in(_CLOSED),
        )
        .order_by(Project.created_at, Project.id)
    ).all()
    for project_id in ids:
        # Read under the lock: a status read before it could be older than the one Quilt has.
        project = session.get(Project, project_id, with_for_update=True, populate_existing=True)
        sync_project(session, project)
        session.commit()


def _answers_for_commitment(session: Session, project: Project) -> str:
    """The Patchwork ID that Quilt records for a change that no one person made: the admin who last changed the
    project's providers, or else whoever made the last change of its budget. Quilt refuses an event without one."""
    return session.scalar(
        sa.select(AuditEvent.actor_sub)
        .where(AuditEvent.project_id == project.id, AuditEvent.action == AUDIT_PROVIDERS_CHANGED)
        .order_by(AuditEvent.created_at.desc())
        .limit(1)
    ) or session.scalar(
        sa.select(User.weave_sub)
        .join(BudgetEntry, BudgetEntry.actor_id == User.id)
        .where(BudgetEntry.project_id == project.id)
        .order_by(BudgetEntry.created_at.desc(), BudgetEntry.id)
        .limit(1)
    )


def _sync_cash_commitment(session: Session, project: Project, *, external_id: str, now: datetime) -> None:
    """Keep only what can become cash spend committed in Quilt: nothing for a project that needs no cash
    (`needs_no_cash`), else the budget less what the project spent without cash (partner compute, a cloud's credits).
    `withheld` is what is out of Quilt's commitment because of these events, and it should equal that spend. A ledger
    cut that Quilt had no commitment left for takes its part of it.

    Runs last, on what Quilt knows after this sync's own events: a correction of old cash spend can give Quilt a
    commitment back. While any event of the project waits as refused, none is added: an admin's Retry would then apply
    both. A dismissed one doesn't count, so it's made up for with the amount that is right by then."""
    no_cash = needs_no_cash(session, project)
    count = 0
    session.flush()
    rows = {
        row.id: row for row in session.scalars(sa.select(QuiltOutbox).where(QuiltOutbox.external_id == external_id))
    }
    if any(row.state is QuiltOutboxState.FAILED for row in rows.values()):
        return
    withheld = 0
    while (row := rows.get(event_id("cash_commitment", project.id, count))) is not None:
        count += 1
        if row.state is not QuiltOutboxState.SKIPPED:
            withheld += row.payload["amount_cents"] * (1 if row.type == BUDGET_RELEASED else -1)
    latest = budget.latest_snapshot(session, project)
    not_cash_spend = latest.estimated_spend_cents - latest.cash_cents if latest is not None else 0
    if not no_cash and not count and not not_cash_spend:
        return  # Only ever cash: the ledger and the spend say it all.
    cuts = session.scalars(
        sa.select(BudgetEntry).where(BudgetEntry.project_id == project.id, BudgetEntry.amount_cents < 0)
    )
    for cut in cuts:
        # The payload has what was asked of Quilt, also for a dismissed event: an admin decided on that part.
        if (row := rows.get(event_id("budget", cut.id))) is not None:
            withheld += cut.amount_cents + row.payload["amount_cents"]

    replay = _replay(session, external_id)
    # What Krater has left, less what Quilt has: it covers its overspend with a commitment first. Neither way goes
    # past it.
    missing = max(0, budget.remaining_cents(session, project)) - replay.remaining_cents + replay.overspend_cents
    closed = project.status in _CLOSED
    if no_cash:
        type, amount = BUDGET_RELEASED, replay.remaining_cents
    elif withheld > not_cash_spend:
        type, amount = BUDGET_COMMITTED, min(withheld - not_cash_spend, missing)
        if closed or amount < SPENT_MIN_CENTS:
            return
    else:
        type, amount = BUDGET_RELEASED, min(not_cash_spend - withheld, -missing, replay.remaining_cents)
        if not closed and amount < max(SPENT_MIN_CENTS, budget.ceiling_cents(session, project) // 100):
            return
    if amount <= 0:
        return
    _enqueue(
        session,
        event_uuid=event_id("cash_commitment", project.id, count),
        type=type,
        external_id=external_id,
        data={
            "external_id": external_id,
            "amount_cents": amount,
            "actor_sub": _answers_for_commitment(session, project),
        },
        occurred_at=now,
    )


def _enqueue_budget_entry(
    session: Session, entry: BudgetEntry, *, event_uuid: uuid.UUID, actor_sub: str, external_id: str, remaining: int
) -> int:
    """Add the event for one ledger entry and return Quilt's remaining commitment after it.

    A positive amount is `budget.committed`. A negative amount is `budget.released`, capped at Quilt's
    remaining commitment: Quilt refuses a release above it (422 `release_exceeds_commitment`), and it can
    be lower than Krater's `ceiling - spend` after spend went past the ceiling or an admin cut the
    budget below the spend. A zero amount, or a release with nothing left to release, is stored as
    `skipped` so it is never sent later, out of order.
    """
    occurred_at = entry.created_at
    if entry.amount_cents > 0:
        _enqueue(
            session,
            event_uuid=event_uuid,
            type=BUDGET_COMMITTED,
            external_id=external_id,
            data={"external_id": external_id, "amount_cents": entry.amount_cents, "actor_sub": actor_sub},
            occurred_at=occurred_at,
        )
        return remaining + entry.amount_cents

    release = min(-entry.amount_cents, remaining)
    if release <= 0:
        note = "Zero ledger entry." if entry.amount_cents == 0 else "Nothing left to release in Quilt."
        _enqueue(
            session,
            event_uuid=event_uuid,
            type=BUDGET_RELEASED if entry.amount_cents < 0 else BUDGET_COMMITTED,
            external_id=external_id,
            data={"external_id": external_id, "amount_cents": 0, "actor_sub": actor_sub},
            occurred_at=occurred_at,
            state=QuiltOutboxState.SKIPPED,
            note=note,
        )
        return remaining
    if release < -entry.amount_cents:
        logger.info(
            "quilt: release of ledger entry %s capped at %d cents, Quilt's remaining commitment", entry.id, release
        )
    _enqueue(
        session,
        event_uuid=event_uuid,
        type=BUDGET_RELEASED,
        external_id=external_id,
        data={"external_id": external_id, "amount_cents": release, "actor_sub": actor_sub},
        occurred_at=occurred_at,
    )
    return remaining - release


def backfill_all(session: Session) -> int:
    """Run `sync_project` over every project, oldest first, and return how many outbox rows it added.

    Safe to run again: a second run adds nothing (see the module docstring). Flushes, doesn't commit.
    """
    before = session.scalar(sa.select(sa.func.count()).select_from(QuiltOutbox)) or 0
    for project in session.scalars(sa.select(Project).order_by(Project.created_at, Project.id)).all():
        sync_project(session, project)
    after = session.scalar(sa.select(sa.func.count()).select_from(QuiltOutbox)) or 0
    return after - before


# --------------------------------------------------------------------------------------------------
# Admin: see and unblock delivery
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DeliveryOverview:
    """What `/admin` shows about delivery to Quilt."""

    pending_count: int
    #: Pending rows that Quilt answered with an error at least once (they wait for a retry).
    retrying: list[QuiltOutbox]
    #: Rows Quilt refused for good. Each one blocks the later events of its submission.
    failed: list[QuiltOutbox]
    #: Of `failed`, the ids an admin may dismiss (`can_dismiss`).
    dismissable: frozenset[uuid.UUID] = frozenset()


def delivery_overview(session: Session, actor: Actor) -> DeliveryOverview:
    """The outbox rows an admin may need to act on. Admin only."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may see delivery to Quilt.")
    pending_count = session.scalar(
        sa.select(sa.func.count()).select_from(QuiltOutbox).where(QuiltOutbox.state == QuiltOutboxState.PENDING)
    )
    retrying = session.scalars(
        sa.select(QuiltOutbox)
        # Tried at least once: a setup error (401, 403) isn't counted in `attempts`, but it's still waiting.
        .where(
            QuiltOutbox.state == QuiltOutboxState.PENDING,
            sa.or_(QuiltOutbox.attempts > 0, QuiltOutbox.first_attempted_at.is_not(None)),
        )
        .order_by(QuiltOutbox.seq)
        .limit(100)
    ).all()
    failed = session.scalars(
        sa.select(QuiltOutbox).where(QuiltOutbox.state == QuiltOutboxState.FAILED).order_by(QuiltOutbox.seq)
    ).all()
    return DeliveryOverview(
        pending_count=int(pending_count or 0),
        retrying=list(retrying),
        failed=list(failed),
        dismissable=frozenset(row.id for row in failed if can_dismiss(row)),
    )


#: Quilt's answer to a `submission.created` it has already: the submission is there, so later events can apply.
_QUILT_HAS_THE_SUBMISSION = "submission_exists"


def can_dismiss(row: QuiltOutbox) -> bool:
    """Whether an admin may give up on `row`. Not a `submission.created` Quilt doesn't have: without it Quilt can
    never apply the project's later events (they'd retry `unknown_submission` for ever), so fix the cause and retry
    it instead. Fine when Quilt answered that it has the submission already."""
    if row.state not in (QuiltOutboxState.FAILED, QuiltOutboxState.PENDING):
        return False
    return row.type != SUBMISSION_CREATED or row.last_error == _QUILT_HAS_THE_SUBMISSION


def _admin_row(session: Session, actor: Actor, row_id: uuid.UUID, reason: str) -> QuiltOutbox:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change delivery to Quilt.")
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    external_id = session.scalar(sa.select(QuiltOutbox.external_id).where(QuiltOutbox.id == row_id))
    if external_id is None:
        raise NotFound(f"No Quilt event with id {row_id}.")
    # The project first, as in `sync_project`: the audit event's foreign key takes a weaker lock on it, and a sync that
    # holds one too would then deadlock with `_sync_after_admin`.
    session.execute(sa.select(Project.id).where(Project.id == uuid.UUID(external_id)).with_for_update())
    row = session.scalars(
        sa.select(QuiltOutbox)
        .where(QuiltOutbox.id == row_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    return row


def _sync_after_admin(session: Session, row: QuiltOutbox) -> None:
    """Set the commitment right now that `row` is decided: nothing else syncs a project that runs nothing. Only the
    commitment: a full `sync_project` would send a dismissed change of the submission again. `_admin_row` has locked the
    project."""
    project = session.get(Project, uuid.UUID(row.external_id), populate_existing=True)
    _sync_cash_commitment(session, project, external_id=row.external_id, now=datetime.now(UTC))


def _audit(session: Session, actor: Actor, action: str, row: QuiltOutbox, reason: str) -> AuditEvent:
    project = session.get(Project, uuid.UUID(row.external_id))
    return audit.record(
        session,
        actor,
        action,
        project=project,
        payload={"event_id": str(row.id), "type": row.type, "last_status": row.last_status},
        reason=reason,
    )


def admin_retry(session: Session, actor: Actor, *, row_id: uuid.UUID, reason: str) -> QuiltOutbox:
    """Send a failed event again, with the same id and payload, on the next run. Admin only.

    For when the cause was fixed on Quilt's side. Writes an `AuditEvent`.
    """
    row = _admin_row(session, actor, row_id, reason)
    if row.state is not QuiltOutboxState.FAILED:
        raise InvalidState("Only a failed event can be retried.")
    row.state = QuiltOutboxState.PENDING
    row.next_attempt_at = None
    session.flush()
    _audit(session, actor, "quilt_event_retry", row, reason)
    _sync_after_admin(session, row)
    return row


def admin_dismiss(session: Session, actor: Actor, *, row_id: uuid.UUID, reason: str) -> QuiltOutbox:
    """Give up on a failed or pending event, so the later events of its submission can go. Admin only.

    The event is never sent. Later releases are capped to what Quilt then has (see `sync_project`).
    Writes an `AuditEvent`.
    """
    row = _admin_row(session, actor, row_id, reason)
    if row.state not in (QuiltOutboxState.FAILED, QuiltOutboxState.PENDING):
        raise InvalidState("Only a failed or pending event can be dismissed.")
    if not can_dismiss(row):
        raise InvalidState(
            "Quilt doesn't have this project without this event, so none of its later events could reach Quilt. "
            "Fix what Quilt refused, then retry it."
        )
    row.state = QuiltOutboxState.SKIPPED
    row.next_attempt_at = None
    session.flush()
    _audit(session, actor, "quilt_event_dismiss", row, reason)
    _sync_after_admin(session, row)
    return row


__all__ = [
    "DeliveryOverview",
    "admin_dismiss",
    "admin_retry",
    "can_dismiss",
    "delivery_overview",
    "BUDGET_COMMITTED",
    "BUDGET_RELEASED",
    "EVENT_ID_NAMESPACE",
    "SPEND_CORRECTED",
    "SPEND_RECORDED",
    "SUBMISSION_CREATED",
    "SUBMISSION_UPDATED",
    "backfill_all",
    "event_id",
    "project_url",
    "sync_project",
]
