"""Krater Compute's admin pages: `/admin/compute` (the stop switch, the organization-wide limits and the global
defaults), `/admin/compute/projects/{id}` (one project's overrides), `/admin/compute/overview` (spend, machines and
storage by project), `/admin/compute/partner` (partner compute's machines, their tokens and use, and each machine's
own) and `/admin/compute/queue` (the queue and its priorities). Admins only; every change needs a reason and writes an
`AuditEvent` (`krater.partner.machine_tokens`, `krater.services.compute_settings`, `krater.services.compute_halt`)."""

from __future__ import annotations

import csv
import io
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import job_shell, relays, search_quota, sif_upload
from krater.compute.search_pacing import LOW_QUOTA_FRACTION
from krater.config import get_settings
from krater.db import get_session
from krater.models import (
    ComputeInstance,
    ComputeJob,
    ComputeJobState,
    ComputeSettings,
    Project,
    SpendReconciliation,
)
from krater.models.compute_settings import GLOBAL_ID
from krater.partner.loans import HOURS_MAX as LEND_HOURS_MAX
from krater.partner.loans import possible as loans_possible
from krater.partner.loans import release as release_to_staging
from krater.partner.loans import take_back as take_back_from_staging
from krater.partner.machine_tokens import approve as approve_machine
from krater.partner.machine_tokens import cancel as cancel_machine_token
from krater.partner.machine_tokens import remove as remove_machine
from krater.providers.money import microusd_to_usd, usd_to_microusd
from krater.providers.types import SearchQuota
from krater.services import (
    budget,
    compute_halt,
    compute_jobs,
    compute_settings,
    compute_watch,
    ops_alerts,
    partner_usage,
    provider_settings,
    queue_priority,
)
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.storage import places
from krater.web.charts import metric_chart_svg
from krater.web.csrf import verify_csrf_token
from krater.web.deps import require_admin
from krater.web.flash import flash
from krater.web.forms import PostedForm
from krater.web.templates import templates
from krater.worker.app import after_override, kick_compute, kick_quilt_delivery

router = APIRouter()


def _field_rows(
    values: dict[str, int | None], posted: dict[str, str] | None, fields=compute_settings.POLICY_FIELDS
) -> list[dict]:
    """One row per field for the form: its spec, and the value to show (what was posted, after an error)."""
    rows = []
    for field in fields:
        shown = (
            posted.get(field.name, "")
            if posted is not None
            else compute_settings.format_value(field, values[field.name])
        )
        rows.append({"field": field, "value": shown})
    return rows


def _parse_form(
    form, *, allow_blank: bool, fields=compute_settings.POLICY_FIELDS
) -> tuple[dict[str, int | None], dict[str, str], dict[str, str]]:
    """Parse every field of `fields` from `form`. Returns (values, posted strings, errors)."""
    values: dict[str, int | None] = {}
    posted: dict[str, str] = {}
    errors: dict[str, str] = {}
    for field in fields:
        raw = str(form.get(field.name, ""))
        posted[field.name] = raw
        try:
            value = compute_settings.parse_value(field, raw)
        except ValidationFailed as exc:
            errors.update(exc.errors)
            continue
        if value is None and not allow_blank:
            errors[field.name] = f"Enter a value for {field.label.lower()}."
        values[field.name] = value
    return values, posted, errors


def _quota_view(db_session: Session, now: datetime) -> dict | None:
    row = search_quota.latest(db_session)
    if row is None:
        return None
    quota = SearchQuota(limit=row.limit_rows, remaining=row.remaining_rows, reset_at=row.reset_at)
    return {
        "row": row,
        "reset_passed": now >= row.reset_at,
        "exhausted": quota.exhausted(now),
        "low": quota.fraction_left(now) < LOW_QUOTA_FRACTION,
    }


def _switch_view(db_session: Session) -> dict:
    """The stop switch's state: whether an admin stopped compute (when, and why), or a spending cap did."""
    compute_settings.global_policy(db_session)  # the row exists
    row = db_session.get(ComputeSettings, GLOBAL_ID)
    return {
        "paused_at": row.paused_at,
        "paused_reason": row.paused_reason,
        "paused_mode": row.paused_mode or compute_halt.STOP_EMERGENCY,
        "halted_since": row.halted_since,
        "halt_reason": row.halt_reason,
        "compute_on": get_settings().compute_on,
    }


def _usd_text(microusd: int | None) -> str:
    return "" if microusd is None else f"{microusd_to_usd(microusd).normalize():f}"


def _days_text(minutes: int | None) -> str:
    return (
        "" if minutes is None else format((Decimal(minutes) / (24 * 60)).quantize(Decimal("0.0001")).normalize(), "f")
    )


def _parse_days(raw: str) -> int | None:
    """Days, like "30" or "0.5", as whole minutes. Blank is `None`: the provider's default."""
    if not raw:
        return None
    try:
        return int((Decimal(raw) * 24 * 60).to_integral_value())
    except (ArithmeticError, ValueError):
        raise ValidationFailed({"max_runtime": "Enter a number of days, like 30, or leave it blank."}) from None


def _parse_machine_hour(raw: str) -> int | None:
    if not raw:
        return None
    try:
        return usd_to_microusd(Decimal(raw))
    except (ArithmeticError, ValueError):
        raise ValidationFailed({"machine_hour": "Enter a price in USD, like 0.15, or leave it blank."}) from None


_TRANSFER_FIELD = next(f for f in compute_settings.POLICY_FIELDS if f.name == "transfer_cap_microusd_per_gb")


#: What Krater may do for a cluster job, each a tick on the provider's form.
CLUSTER_RULES = ("cluster_holds_machines", "cluster_stops_to_replace", "cluster_stops_to_start", "cluster_wait_is_free")

#: How many machines Krater lends to staging by itself, and how many free ones it keeps.
LOAN_FIELDS = ("lend_most", "lend_keep")

#: The limits of shells in jobs, by their field.
SHELL_FIELDS = (
    ("shell_minutes", "Longest session (minutes)", job_shell.MINUTES),
    ("shell_idle_minutes", "Ends without typing after (minutes)", job_shell.IDLE_MINUTES),
    ("shell_max_mb", "Most data of a session (MB)", job_shell.MAX_MB),
)


def _whole_or_none(raw: str, field: str) -> int | None:
    if not raw:
        return None
    if not raw.isdecimal():
        raise ValidationFailed({field: "Enter a whole number, or leave it blank for none."})
    return int(raw)


def _providers_view(db_session: Session, *, errors=None, posted=None) -> list[dict]:
    """Each registered provider's own settings (`krater.services.provider_settings`), for its row on the page."""
    enabled = {info.name for info in providers.enabled(get_settings())}
    rows = []
    for name, info in sorted(providers.registered().items()):
        own = provider_settings.get(db_session, name)
        mine = posted if posted is not None and posted.get("provider") == name else None
        rows.append(
            {
                "name": name,
                "title": info.title,
                "enabled": name in enabled,
                "bids": info.capabilities.bids,
                "free": info.funding == providers.FUNDING_FREE,
                "settings": own,
                "multiplier": mine["price_multiplier"]
                if mine
                else provider_settings.format_multiplier(own.price_multiplier_bp),
                "transfer_cap": mine["transfer_cap"]
                if mine
                else compute_settings.format_value(_TRANSFER_FIELD, own.transfer_cap_microusd_per_gb),
                "max_concurrent": mine.get("max_concurrent", "")
                if mine
                else ("" if own.max_concurrent_per_project is None else str(own.max_concurrent_per_project)),
                "machine_hour": mine.get("machine_hour", "") if mine else _usd_text(own.machine_hour_microusd),
                "default_machine_hour": _usd_text(info.machine_hour_microusd),
                "max_runtime": mine.get("max_runtime", "") if mine else _days_text(own.max_runtime_minutes),
                "default_max_runtime": _days_text(info.max_runtime_minutes),
                "clusters": info.clusters,
                # Also with a number set: an admin must be able to clear it.
                "lends": info.clusters
                and (loans_possible(db_session) or own.lend_most is not None or own.lend_keep is not None),
                "max_cluster_machines": mine.get("max_cluster_machines", "")
                if mine
                else ("" if own.max_cluster_machines is None else str(own.max_cluster_machines)),
                "relay": info.relay,
                "relay_shares": mine.get("relay_shares", "") if mine else ", ".join(map(str, own.relay_shares or [])),
                "share_port": mine.get("share_port", "") if mine else str(own.share_port or ""),
                "share_copies": mine.get("share_copies", "") if mine else str(own.share_copies or ""),
                "silent_alert_minutes": mine.get("silent_alert_minutes", "")
                if mine
                else str(own.silent_alert_minutes or ""),
                **{
                    name: mine.get(name, "")
                    if mine
                    else ("" if getattr(own, name) is None else str(getattr(own, name)))
                    for name in LOAN_FIELDS
                },
                **{rule: mine.get(rule) == "on" if mine else getattr(own, rule) for rule in CLUSTER_RULES},
                "has_shells": info.shells,
                "shells": mine.get("shells") == "on" if mine else own.shells,
                "shell_limits": [
                    {
                        "name": limit,
                        "label": label,
                        "value": mine.get(limit, "") if mine else ("" if value is None else str(value)),
                        "default": default,
                    }
                    for limit, label, default in SHELL_FIELDS
                    for value in [getattr(own, limit)]
                ],
                "reason": mine["reason"] if mine else "",
                "errors": (errors or {}) if mine else {},
            }
        )
    return rows


def _global_page(
    request: Request,
    db_session: Session,
    *,
    provider_errors=None,
    provider_posted=None,
    errors=None,
    posted=None,
    reason="",
    org_errors=None,
    org_posted=None,
    org_reason="",
    switch_errors=None,
    switch_reason="",
    status_code=200,
):
    policy = compute_settings.global_policy(db_session)
    overrides = [
        {
            "project": project,
            "fields": [
                (field, compute_settings.format_value(field, values[field.name]))
                for field in compute_settings.POLICY_FIELDS
                if values[field.name] is not None
            ],
        }
        for project, values in compute_settings.projects_with_overrides(db_session)
    ]
    return templates.TemplateResponse(
        request,
        "admin/compute.html",
        {
            "rows": _field_rows(policy.values(), posted),
            "org_rows": _field_rows(
                compute_settings.org_limits(db_session).values(), org_posted, compute_settings.ORG_FIELDS
            ),
            "org_errors": org_errors or {},
            "org_reason": org_reason,
            "switch": _switch_view(db_session),
            "provider_rows": _providers_view(db_session, errors=provider_errors, posted=provider_posted),
            "global_transfer_cap": compute_settings.format_value(_TRANSFER_FIELD, policy.transfer_cap_microusd_per_gb),
            "switch_errors": switch_errors or {},
            "switch_reason": switch_reason,
            "caps": compute_halt.cap_statuses(db_session, datetime.now(UTC)),
            "quota": _quota_view(db_session, datetime.now(UTC)),
            "problems": ops_alerts.recent(db_session, now=datetime.now(UTC)),
            "overrides": overrides,
            "mismatches": [
                (check, db_session.get(Project, check.project_id))
                for check in db_session.scalars(
                    sa.select(SpendReconciliation)
                    .where(SpendReconciliation.alerted.is_(True))
                    .order_by(SpendReconciliation.checked_at.desc())
                    .limit(20)
                )
            ],
            "errors": errors or {},
            "reason": reason,
        },
        status_code=status_code,
    )


@router.get("/admin/compute")
def compute_settings_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    return _global_page(request, db_session)


@router.post("/admin/compute", dependencies=[Depends(verify_csrf_token)])
def update_compute_settings(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    reason = str(form.get("reason", ""))
    values, posted, errors = _parse_form(form, allow_blank=False)
    if not errors:
        try:
            compute_settings.update_global(db_session, actor, values=values, reason=reason)  # type: ignore[arg-type]
        except ValidationFailed as exc:
            errors = exc.errors
    if errors:
        db_session.rollback()
        return _global_page(request, db_session, errors=errors, posted=posted, reason=reason, status_code=422)
    db_session.commit()
    flash(request, "Compute defaults saved.", "success")
    return RedirectResponse("/admin/compute", status_code=303)


@router.post("/admin/compute/limits", dependencies=[Depends(verify_csrf_token)])
def update_org_limits(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    reason = str(form.get("reason", ""))
    values, posted, errors = _parse_form(form, allow_blank=False, fields=compute_settings.ORG_FIELDS)
    if not errors:
        try:
            compute_settings.update_org_limits(db_session, actor, values=values, reason=reason)  # type: ignore[arg-type]
        except ValidationFailed as exc:
            errors = exc.errors
    if errors:
        db_session.rollback()
        return _global_page(
            request, db_session, org_errors=errors, org_posted=posted, org_reason=reason, status_code=422
        )
    db_session.commit()
    flash(request, "Organization limits saved.", "success")
    return RedirectResponse("/admin/compute#limits", status_code=303)


@router.post("/admin/compute/stop", dependencies=[Depends(verify_csrf_token)])
def stop_all_compute(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    reason = str(form.get("reason", ""))
    mode = str(form.get("mode", compute_halt.STOP_REGULAR))
    try:
        compute_halt.pause(db_session, actor, reason=reason, now=datetime.now(UTC), mode=mode)
    except ValidationFailed as exc:
        db_session.rollback()
        return _global_page(request, db_session, switch_errors=exc.errors, switch_reason=reason, status_code=422)
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse("/admin/compute", status_code=303)
    db_session.commit()
    if mode == compute_halt.STOP_EMERGENCY:
        message = "Emergency stop. Within a minute Krater stops every running machine, without saving."
    else:
        message = (
            "Compute stopped. Within a minute Krater starts nothing new and asks every running machine to save its "
            "work; each stops once it has, or after the box sync deadline."
        )
    flash(request, message, "success")
    return RedirectResponse("/admin/compute", status_code=303)


@router.post("/admin/compute/start", dependencies=[Depends(verify_csrf_token)])
def start_all_compute(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    reason = str(form.get("reason", ""))
    try:
        compute_halt.resume(db_session, actor, reason=reason, now=datetime.now(UTC))
    except ValidationFailed as exc:
        db_session.rollback()
        return _global_page(request, db_session, switch_errors=exc.errors, switch_reason=reason, status_code=422)
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse("/admin/compute", status_code=303)
    db_session.commit()
    flash(request, "Compute is back on. Queued jobs start on the next pass, within a minute.", "success")
    return RedirectResponse("/admin/compute", status_code=303)


# -- Overview ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    key: str
    label: str
    days: int | None  # None: the calendar month (`month`) or all time (`all`)


PERIODS = (
    Period("7d", "Last 7 days", 7),
    Period("30d", "Last 30 days", 30),
    Period("month", "This month", None),
    Period("all", "All time", None),
)
_PERIODS = {period.key: period for period in PERIODS}


def _period_start(period: Period, now: datetime) -> datetime | None:
    if period.days is not None:
        return now - timedelta(days=period.days)
    if period.key == "month":
        return compute_halt.month_start(now)
    return None


@router.get("/admin/compute/overview")
def compute_overview_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    period: Annotated[str, Query()] = "30d",
):
    now = datetime.now(UTC)
    chosen = _PERIODS.get(period, _PERIODS["30d"])
    in_period = compute_halt.spend_since(db_session, _period_start(chosen, now))
    all_time = compute_halt.spend_since(db_session, None)
    storage = compute_watch.storage_by_project(db_session)
    job_images = compute_watch.job_images_by_project(db_session)
    machines = dict(
        db_session.execute(
            sa.select(ComputeJob.project_id, sa.func.count())
            .select_from(ComputeInstance)
            .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
            .where(compute_jobs.IN_USE)
            .group_by(ComputeJob.project_id)
        ).all()
    )
    queued = dict(
        db_session.execute(
            sa.select(
                ComputeJob.project_id,
                sa.func.count(sa.distinct(sa.func.coalesce(ComputeJob.cluster_id, ComputeJob.id))),
            )
            .where(ComputeJob.state == ComputeJobState.QUEUED)
            .group_by(ComputeJob.project_id)
        ).all()
    )
    latest_checks = {
        check.project_id: check
        for check in db_session.scalars(
            sa.select(SpendReconciliation)
            .ext(distinct_on(SpendReconciliation.project_id))
            .order_by(SpendReconciliation.project_id, SpendReconciliation.checked_at.desc())
        )
    }
    project_ids = set(all_time) | set(storage) | set(machines) | set(queued)
    projects = db_session.scalars(sa.select(Project).where(Project.id.in_(project_ids))).all() if project_ids else []
    rows = []
    for project in projects:
        policy = compute_settings.effective_policy(db_session, project)
        ceiling = budget.ceiling_cents(db_session, project)
        total = all_time.get(project.id, 0)
        rows.append(
            {
                "project": project,
                "period_cents": in_period.get(project.id, 0),
                "total_cents": total,
                "ceiling_cents": ceiling,
                "remaining_cents": ceiling - budget.latest_spend_cents(db_session, project),
                "machines": machines.get(project.id, 0),
                "max_machines": policy.max_machines,
                "queued": queued.get(project.id, 0),
                "storage_bytes": storage.get(project.id, 0),
                "job_image_bytes": job_images.get(project.id, 0),
                "quota_bytes": policy.storage_quota_gb * 1024**3,
                "check": latest_checks.get(project.id),
            }
        )
    rows.sort(key=lambda row: (row["period_cents"], row["total_cents"], row["storage_bytes"]), reverse=True)

    settings = get_settings()
    stored, images, counted_at = compute_watch.storage_totals(db_session)
    checks = list(latest_checks.values())
    return templates.TemplateResponse(
        request,
        "admin/compute_overview.html",
        {
            "periods": PERIODS,
            "period": chosen,
            "rows": rows,
            "period_total_cents": sum(row["period_cents"] for row in rows),
            "caps": compute_halt.cap_statuses(db_session, now),
            "switch": _switch_view(db_session),
            "credit": compute_watch.latest_credit(db_session),
            "credit_alert_cents": compute_settings.org_limits(db_session).credit_alert_cents,
            "stored_bytes": stored,
            "image_bytes": images,
            "job_images_apart": places.apart(settings, places.IMAGES),
            "pictures_apart": places.apart(settings, places.GALLERY),
            "counted_at": counted_at,
            "capacity_bytes": places.written(settings, places.COMPUTE).capacity_gb * 1024**3,
            "store_alert_percent": compute_watch.STORE_ALERT_PERCENT,
            "default_quota_gb": compute_settings.global_policy(db_session).storage_quota_gb,
            "checks_estimate_microusd": sum(check.estimate_microusd for check in checks),
            "checks_actual_microusd": sum(check.actual_microusd for check in checks),
            "machines_total": sum(machines.values()),
            "queued_total": sum(queued.values()),
            "now": now,
        },
    )


@router.get("/admin/compute/partner")
def partner_compute_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    format: Annotated[str, Query()] = "html",
    by: Annotated[str, Query()] = "",
):
    """Partner compute's machines, and its GPU-hours and notional value per month. `?format=csv` is the report for
    grants: totals per month, with no site codes. `&by=site` splits it by site code, for Patchwork's own use."""
    periods = partner_usage.by_month(db_session)
    if format == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        split = by == "site"
        use = get_settings().compute_partner_use
        # Without loans there is one file for all hours, and nothing to tell apart.
        says_use = use == "testing" or loans_possible(db_session)
        writer.writerow(
            ["month", *(["site"] if split else []), "gpu_hours", "notional_value_usd", *(["use"] if says_use else [])]
        )
        for period in periods:
            for code, usage in period.by_site.items() if split else [(None, period.total)]:
                dollars, cents = divmod(usage.notional_cents, 100)
                writer.writerow(
                    [
                        period.month.strftime("%Y-%m"),
                        *([code] if split else []),
                        usage.gpu_hours,
                        f"{dollars}.{cents:02d}",
                        *([use] if says_use else []),
                    ]
                )
        name = f"partner-compute{'-testing' if use == 'testing' else ''}{'-by-site' if split else ''}"
        return Response(
            out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
        )
    now = datetime.now(UTC)
    sites = partner_usage.sites(db_session, now=now)
    machines = [line for site in sites for line in site.machines]
    return templates.TemplateResponse(
        request,
        "admin/compute_partner.html",
        {
            "periods": periods,
            "sites": sites,
            "names": partner_usage.names(db_session),
            "name_max": partner_usage.NAME_MAX,
            "lend_hours_max": LEND_HOURS_MAX,
            "testing": get_settings().compute_partner_use == "testing",
            "lends": loans_possible(db_session),
            "machines": machines,
            "on_site_token": sum(line.machine.site_token_ok for line in machines),
            "now": now,
            "enabled": "partner" in get_settings().compute_provider_names,
            "machine_rate": provider_settings.machine_rate(db_session, "partner"),
            "silent_alert_minutes": provider_settings.silent_alert_minutes(db_session),
        },
    )


@router.post("/admin/compute/partner/{code}/name", dependencies=[Depends(verify_csrf_token)])
def name_partner(
    request: Request,
    code: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    name: Annotated[str, Form()] = "",
):
    """Set or remove what admins call a partner."""
    try:
        partner_usage.set_name(db_session, actor, code, name)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message) from None
    except ValidationFailed as exc:
        db_session.rollback()
        flash(request, " ".join(exc.errors.values()), "error")
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        flash(request, f"Name of {code} saved.", "success")
    return RedirectResponse(f"/admin/compute/partner#partner-{code}", status_code=303)


@router.post("/admin/compute/partner/machines", dependencies=[Depends(verify_csrf_token)])
def decide_partner_machine(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    """Approve the token that a partner machine asks for, cancel the one it has, or take the machine off the list."""
    reason, decision = str(form.get("reason", "")), str(form.get("decision", ""))
    try:
        try:
            machine_id = uuid.UUID(str(form.get("machine_id", "")))
        except ValueError:
            raise InvalidState("Choose a machine.") from None
        if decision == "approve":
            asked = str(form.get("asked", ""))
            machine = approve_machine(
                db_session, actor, machine_id, asked_sha256=asked, reason=reason, now=datetime.now(UTC)
            )
            message = f"{machine.name} has its token. It gets jobs from its next poll on."
        elif decision == "cancel":
            machine = cancel_machine_token(db_session, actor, machine_id, reason=reason)
            message = f"The token of {machine.name} is cancelled. Its jobs move within a minute or so."
        elif decision == "remove":
            message = f"{remove_machine(db_session, actor, machine_id, reason=reason)} is off the list."
        else:
            raise InvalidState("Choose what to do with the machine.")
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        said = " ".join(exc.errors.values()) if isinstance(exc, ValidationFailed) else exc.message
        flash(request, said, "error")
        return RedirectResponse("/admin/compute/partner#partner-machines", status_code=303)
    db_session.commit()
    flash(request, message, "success")
    return RedirectResponse("/admin/compute/partner#partner-machines", status_code=303)


_GB = 1024**3
_MB = 1024**2
#: A machine's rows are 5 minutes apart or a little more: only a longer hole breaks a chart's line.
_USE_GAP_SECONDS = 15 * 60


def _use_charts(rows: list, *, now: datetime) -> list[dict]:
    """Small charts of a partner machine's last `partner_usage.USE_HOURS`, as a job's page has them."""
    start = now - timedelta(hours=partner_usage.USE_HOURS)
    charts = []

    def chart(caption: str, points: list, *, floor: float = 0, limit: float | None = None, unit: str = "") -> None:
        if unit == "%":
            y_max = 100.0
        else:
            tallest = max((max(mean, peak or 0) for _, mean, peak in points), default=0)
            y_max = max(floor, limit or 0, tallest, 1e-9) * 1.05
        svg = metric_chart_svg(
            points,
            title=caption,
            start=start,
            end=now,
            y_max=y_max,
            unit=unit,
            limit=limit,
            gap_seconds=_USE_GAP_SECONDS,
        )
        if svg:
            charts.append({"caption": caption, "svg": svg})

    def points(name: str, scale: float = 1) -> list:
        return [(r.sampled_at, getattr(r, name) / scale, None) for r in rows if getattr(r, name) is not None]

    def most(name: str, scale: float) -> float | None:
        return max((getattr(r, name) or 0 for r in rows), default=0) / scale or None

    cpu = [(r.sampled_at, r.cpu_percent, r.cpu_peak_percent) for r in rows if r.cpu_percent is not None]
    chart("CPU, %; the band reaches the peak", cpu, unit="%")
    chart("Memory, GB", points("mem_bytes", _GB), limit=most("mem_total_bytes", _GB))
    chart("Disk, GB", points("disk_used_bytes", _GB), limit=most("disk_total_bytes", _GB))
    card = most("net_speed_bps", _MB)
    chart("Network in, MB/s", points("net_in_bps", _MB), limit=card)
    chart("Network out, MB/s", points("net_out_bps", _MB), limit=card)

    def gpu(figure: str) -> list:
        """(time, the GPUs' values) for each row in which a GPU had `figure`."""
        found = ((r.sampled_at, [g for g in r.gpus if figure in g]) for r in rows)
        return [(at, gpus) for at, gpus in found if gpus]

    util = [(at, partner_usage.gpu_util(g), max(each["util"] for each in g)) for at, g in gpu("util")]
    chart("GPU use, % (mean of its GPUs; the band reaches the busiest)", util, unit="%")
    memory = [(at, sum(each["mem_bytes"] for each in g) / _GB, None) for at, g in gpu("mem_bytes")]
    total = max((sum(each["mem_total_bytes"] for each in g) for _, g in gpu("mem_total_bytes")), default=0) / _GB
    chart("GPU memory, GB (all its GPUs)", memory, limit=total or None)
    hottest = [(at, max(each["temp_c"] for each in g), None) for at, g in gpu("temp_c")]
    chart("GPU temperature, \u00b0C (the hottest)", hottest, floor=90)
    power = [(at, sum(each["power_w"] for each in g), None) for at, g in gpu("power_w")]
    watts = max((sum(each["power_limit_w"] for each in g) for _, g in gpu("power_limit_w")), default=0)
    chart("GPU power, W (all its GPUs)", power, limit=watts or None)
    return charts


@router.get("/admin/compute/partner/machines/{machine_id}")
def partner_machine_page(
    request: Request,
    machine_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    now = datetime.now(UTC)
    use = partner_usage.use_of(db_session, machine_id, now=now)
    return templates.TemplateResponse(
        request,
        "admin/compute_partner_machine.html",
        {"use": use, "charts": _use_charts(use.rows, now=now), "hours": partner_usage.USE_HOURS},
    )


@router.post("/admin/compute/partner/machines/{machine_id}/lend", dependencies=[Depends(verify_csrf_token)])
def lend_partner_machine(
    machine_id: uuid.UUID,
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    action: Annotated[str, Form()],
    hours: Annotated[str, Form()] = "",
    keep: Annotated[bool, Form()] = False,
    stop_jobs: Annotated[bool, Form()] = False,
    reason: Annotated[str, Form()] = "",
):
    """Release a machine to staging, or take it back."""
    try:
        if action == "take_back":
            machine = take_back_from_staging(db_session, actor, machine_id, reason=reason, now=datetime.now(UTC))
            said = f"{machine.name} comes back from staging. That can take a few minutes: staging's jobs save first."
        elif action == "release":
            number = int(hours) if hours.strip().isascii() and hours.strip().isdigit() and len(hours) < 6 else None
            machine = release_to_staging(
                db_session,
                actor,
                machine_id,
                hours=number,
                keep=keep,
                stop_jobs=stop_jobs,
                reason=reason,
                now=datetime.now(UTC),
            )
            said = f"{machine.name} goes to staging once no job is left on it."
        else:
            raise ValidationFailed({"action": "Choose what to do with the machine."})
    except (ValidationFailed, InvalidState) as exc:
        db_session.rollback()
        flash(request, exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values()), "error")
    else:
        db_session.commit()
        kick_compute()  # jobs on it save now, not at the next pass
        flash(request, said, "success")
    return RedirectResponse("/admin/compute/partner#partner-machines", status_code=303)


@router.post("/admin/compute/partner/machines/{machine_id}/clear", dependencies=[Depends(verify_csrf_token)])
def clear_partner_machine(
    machine_id: uuid.UUID,
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    reason: Annotated[str, Form()] = "",
):
    """Let jobs use a machine again that Krater keeps them from."""
    try:
        machine = partner_usage.clear(db_session, actor, machine_id, reason=reason, now=datetime.now(UTC))
    except (ValidationFailed, InvalidState) as exc:
        db_session.rollback()
        flash(request, exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values()), "error")
    else:
        db_session.commit()
        flash(request, f"Jobs may use {machine.name} again.", "success")
    return RedirectResponse("/admin/compute/partner#partner-machines", status_code=303)


def _get_project(db_session: Session, project_id: uuid.UUID) -> Project:
    project = db_session.get(Project, project_id)
    if project is None:
        raise NotFound("No such project.")
    return project


def _project_page(
    request: Request,
    db_session: Session,
    project: Project,
    *,
    errors=None,
    posted=None,
    reason="",
    status_code=200,
    provider_errors=None,
    sif_errors=None,
    shell_errors=None,
    priority_errors=None,
):
    overrides = compute_settings.project_overrides(db_session, project)
    defaults = compute_settings.global_policy(db_session).values()
    rows = _field_rows(overrides, posted)
    for row in rows:
        row["default"] = compute_settings.format_value(row["field"], defaults[row["field"].name])
    return templates.TemplateResponse(
        request,
        "admin/compute_project.html",
        {
            "project": project,
            "rows": rows,
            "errors": errors or {},
            "reason": reason,
            "all_providers": list(providers.registered().values()),
            "enabled_providers": {info.name for info in providers.enabled(get_settings())},
            "allowed_providers": provider_settings.allowed_for(db_session, project),
            "provider_errors": provider_errors or {},
            "sifs_allowed": sif_upload.allowed(db_session, project.id),
            "sifs_possible": sif_upload.possible(get_settings()),
            "sifs_scanned": get_settings().compute_image_scans,
            "sif_errors": sif_errors or {},
            "shells_allowed": job_shell.allowed(db_session, project.id),
            "shells_on": any(job_shell.on_for(db_session, info.name) for info in providers.enabled(get_settings())),
            "shell_errors": shell_errors or {},
            "priority": queue_priority.of_project(db_session, project),
            "priorities": queue_priority.LEVELS,
            "priority_errors": priority_errors or {},
        },
        status_code=status_code,
    )


@router.get("/admin/compute/projects/{project_id}")
def project_compute_settings_page(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    return _project_page(request, db_session, _get_project(db_session, project_id))


@router.post("/admin/compute/projects/{project_id}", dependencies=[Depends(verify_csrf_token)])
def update_project_compute_settings(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    project = _get_project(db_session, project_id)
    reason = str(form.get("reason", ""))
    values, posted, errors = _parse_form(form, allow_blank=True)
    if not errors:
        try:
            compute_settings.set_project_overrides(db_session, actor, project=project, overrides=values, reason=reason)
        except ValidationFailed as exc:
            errors = exc.errors
    if errors:
        db_session.rollback()
        return _project_page(request, db_session, project, errors=errors, posted=posted, reason=reason, status_code=422)
    db_session.commit()
    flash(request, "Compute settings for this project saved.", "success")
    return RedirectResponse(f"/admin/compute/projects/{project.id}", status_code=303)


@router.post("/admin/compute/projects/{project_id}/providers", dependencies=[Depends(verify_csrf_token)])
def update_project_providers(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    """Which providers the project's jobs may run on (`provider_settings.set_allowed`)."""
    project = _get_project(db_session, project_id)
    names = None if form.get("mode", "all") == "all" else [str(name) for name in form.getlist("provider")]
    try:
        provider_settings.set_allowed(db_session, actor, project, names, reason=str(form.get("reason", "")))
    except ValidationFailed as exc:
        db_session.rollback()
        return _project_page(request, db_session, project, provider_errors=exc.errors, status_code=422)
    db_session.commit()
    kick_quilt_delivery()
    flash(request, "Providers for this project saved.", "success")
    return RedirectResponse(f"/admin/compute/projects/{project.id}#providers", status_code=303)


@router.post("/admin/compute/projects/{project_id}/sifs", dependencies=[Depends(verify_csrf_token)])
def update_project_sifs(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    allow: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    """Allow the project to run SIFs that its team uploads, or stop it (`sif_upload.allow`)."""
    project = _get_project(db_session, project_id)
    try:
        sif_upload.allow(db_session, actor, project, allow == "yes", reason=reason)
    except ValidationFailed as exc:
        db_session.rollback()
        return _project_page(request, db_session, project, sif_errors=exc.errors, status_code=422)
    except NotAllowed as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        flash(request, "Saved: uploaded SIFs are " + ("allowed." if allow == "yes" else "not allowed."), "success")
    return RedirectResponse(f"/admin/compute/projects/{project.id}#sifs", status_code=303)


@router.post("/admin/compute/projects/{project_id}/shells", dependencies=[Depends(verify_csrf_token)])
def update_project_shells(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    allow: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    """Stop shells in the project's jobs, or allow them again (`job_shell.allow`)."""
    project = _get_project(db_session, project_id)
    try:
        job_shell.allow(db_session, actor, project, allow == "yes", reason=reason)
    except ValidationFailed as exc:
        db_session.rollback()
        return _project_page(request, db_session, project, shell_errors=exc.errors, status_code=422)
    except NotAllowed as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        flash(request, "Saved: shells are " + ("allowed." if allow == "yes" else "not allowed."), "success")
    return RedirectResponse(f"/admin/compute/projects/{project.id}#shells", status_code=303)


__all__ = ["router"]


@router.post("/admin/compute/projects/{project_id}/priority", dependencies=[Depends(verify_csrf_token)])
def update_project_priority(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    priority: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    """The priority of the project's jobs in the queue (`queue_priority.set_for_project`)."""
    project = _get_project(db_session, project_id)
    try:
        level = queue_priority.parse(priority) or queue_priority.NORMAL
        queue_priority.set_for_project(db_session, actor, project, level, reason=reason)
    except ValidationFailed as exc:
        db_session.rollback()
        return _project_page(request, db_session, project, priority_errors=exc.errors, status_code=422)
    db_session.commit()
    flash(request, f"Saved: this project's jobs have {queue_priority.LEVELS[level]} priority.", "success")
    return RedirectResponse(f"/admin/compute/projects/{project.id}#priority", status_code=303)


@router.get("/admin/compute/queue")
def compute_queue_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    """Every queued job in the order the scheduler starts them, with its priority to change."""
    lines: dict[str, list[dict]] = {}
    projects: dict[uuid.UUID, int] = {}  # looked up once each: a sweep can queue hundreds of one project's jobs
    for job, priority in queue_priority.queue(db_session):
        info = providers.info(job.provider)
        if job.project_id not in projects:
            projects[job.project_id] = queue_priority.of_project(db_session, job.project)
        line = {"job": job, "priority": priority, "project": projects[job.project_id]}
        lines.setdefault(info.title if info is not None else job.provider, []).append(line)
    context = {"queues": lines, "priorities": queue_priority.LEVELS}
    return templates.TemplateResponse(request, "admin/compute_queue.html", context)


@router.post("/admin/compute/queue/{job_id}", dependencies=[Depends(verify_csrf_token)])
def update_job_priority(
    request: Request,
    job_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    priority: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    """Give one job a priority of its own, or its project's again (`queue_priority.set_for_job`)."""
    job = db_session.get(ComputeJob, job_id)
    if job is None:
        raise NotFound("No such job.")
    try:
        before = queue_priority.of_job(db_session, job)
        changed = queue_priority.set_for_job(db_session, actor, job, queue_priority.parse(priority), reason=reason)
    except (ValidationFailed, InvalidState) as exc:
        db_session.rollback()
        flash(request, " ".join(exc.errors.values()) if isinstance(exc, ValidationFailed) else exc.message, "error")
    else:
        db_session.commit()
        level = queue_priority.LEVELS[queue_priority.of_job(db_session, job)]
        if changed:
            was = queue_priority.LEVELS[before]
            after_override(job, actor, "priority", reason=reason, changed=f"{was} → {level}")
        flash(request, f"Saved: {job.whole.name} has {level} priority.", "success")
    return RedirectResponse("/admin/compute/queue", status_code=303)


def _provider_or_404(name: str) -> providers.ProviderInfo:
    info = providers.registered().get(name)
    if info is None:
        raise HTTPException(status_code=404)
    return info


@router.post("/admin/compute/providers/{name}", dependencies=[Depends(verify_csrf_token)])
def update_provider_settings(
    name: str,
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    """A provider's price multiplier, its own transfer cap and, for a provider that bills nothing, its limit on one
    project's jobs at once (`krater.services.provider_settings`)."""
    info = _provider_or_404(name)
    posted = {
        "provider": name,
        "price_multiplier": str(form.get("price_multiplier", "")),
        "transfer_cap": str(form.get("transfer_cap", "")),
        "reason": str(form.get("reason", "")),
    }
    concurrent = provider_settings.UNCHANGED
    if "max_concurrent" in form:
        posted["max_concurrent"] = str(form.get("max_concurrent", "")).strip()
    # Only what the form sent: a page from before a deploy doesn't have these fields, and must not clear them.
    for field in (
        "machine_hour",
        "max_runtime",
        "max_cluster_machines",
        "relay_shares",
        "share_port",
        "share_copies",
        "silent_alert_minutes",
        *LOAN_FIELDS,
    ):
        if field in form:
            posted[field] = str(form.get(field, "")).strip()
    clusters = {}
    if "cluster_rules" in form:  # a tick that is off isn't sent
        posted.update({rule: str(form.get(rule, "")) for rule in CLUSTER_RULES})
        clusters = {rule: posted[rule] == "on" for rule in CLUSTER_RULES}
    if "shell_rules" in form:
        posted["shells"] = str(form.get("shells", ""))
        posted.update({name: str(form.get(name, "")).strip() for name, _, _ in SHELL_FIELDS})
    try:
        multiplier = provider_settings.parse_multiplier(posted["price_multiplier"])
        try:
            cap = compute_settings.parse_value(_TRANSFER_FIELD, posted["transfer_cap"])
        except ValidationFailed:
            raise ValidationFailed({"transfer_cap": "Enter a price in USD per TB, or leave it blank."}) from None
        if "max_concurrent" in posted:
            concurrent = _whole_or_none(posted["max_concurrent"], "max_concurrent")
        if "max_cluster_machines" in posted:
            clusters["max_cluster_machines"] = _whole_or_none(posted["max_cluster_machines"], "max_cluster_machines")
        if "share_port" in posted:
            clusters["share_port"] = _whole_or_none(posted["share_port"], "share_port")
        if "share_copies" in posted:
            clusters["share_copies"] = _whole_or_none(posted["share_copies"], "share_copies")
        for field in ("silent_alert_minutes", *LOAN_FIELDS):
            if field in posted:
                clusters[field] = _whole_or_none(posted[field], field)
        if "shells" in posted:
            clusters["shells"] = posted["shells"] == "on"
            clusters["shell_limits"] = {name: _whole_or_none(posted[name], name) for name, _, _ in SHELL_FIELDS}
        if "relay_shares" in posted:
            try:
                clusters["relay_shares"] = relays.parse(posted["relay_shares"])
            except ValueError:
                raise ValidationFailed({"relay_shares": provider_settings.RELAY_SHARES_HINT}) from None
        provider_settings.update(
            db_session,
            actor,
            name,
            price_multiplier_bp=multiplier,
            transfer_cap_microusd_per_gb=cap,
            reason=posted["reason"],
            max_concurrent_per_project=concurrent,
            machine_hour_microusd=_parse_machine_hour(posted["machine_hour"])
            if "machine_hour" in posted
            else provider_settings.UNCHANGED,
            max_runtime_minutes=_parse_days(posted["max_runtime"])
            if "max_runtime" in posted
            else provider_settings.UNCHANGED,
            **clusters,
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _global_page(request, db_session, provider_errors=exc.errors, provider_posted=posted, status_code=422)
    db_session.commit()
    flash(request, f"{info.title} settings saved. New rentals use them; running machines keep theirs.", "success")
    return RedirectResponse(f"/admin/compute#provider-{name}", status_code=303)


@router.post("/admin/compute/providers/{name}/stop", dependencies=[Depends(verify_csrf_token)])
def stop_provider(
    name: str,
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    info = _provider_or_404(name)
    reason = str(form.get("reason", ""))
    mode = str(form.get("mode", compute_halt.STOP_REGULAR))
    try:
        provider_settings.pause(db_session, actor, name, reason=reason, now=datetime.now(UTC), mode=mode)
    except (ValidationFailed, InvalidState) as exc:
        db_session.rollback()
        flash(request, exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values()), "error")
        return RedirectResponse(f"/admin/compute#provider-{name}", status_code=303)
    db_session.commit()
    flash(
        request, f"{info.title} stopped. Within a minute Krater rents nothing there and stops its machines.", "success"
    )
    return RedirectResponse(f"/admin/compute#provider-{name}", status_code=303)


@router.post("/admin/compute/providers/{name}/start", dependencies=[Depends(verify_csrf_token)])
def start_provider(
    name: str,
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    form: PostedForm,
):
    info = _provider_or_404(name)
    reason = str(form.get("reason", ""))
    try:
        provider_settings.resume(db_session, actor, name, reason=reason, now=datetime.now(UTC))
    except (ValidationFailed, InvalidState) as exc:
        db_session.rollback()
        flash(request, exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values()), "error")
        return RedirectResponse(f"/admin/compute#provider-{name}", status_code=303)
    db_session.commit()
    flash(request, f"{info.title} is back on. Its queued jobs start on the next pass.", "success")
    return RedirectResponse(f"/admin/compute#provider-{name}", status_code=303)
