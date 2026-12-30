"""`/admin/compute/tests`: admins run a short test job or box on any of Krater's compute, one or all at once
(`krater.services.admin_tests`). Admins only."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.db import get_session
from krater.providers import gpus
from krater.providers.money import usd_to_microusd
from krater.registry import Registry, get_registry
from krater.services import admin_tests, budget, compute_halt, people, ssh_keys
from krater.services.actor import Actor
from krater.services.compute_jobs import MICROUSD_PER_CENT
from krater.services.errors import InvalidState, ValidationFailed
from krater.services.launch_rules import hourly_cap_cents
from krater.weave import WeaveClient, get_weave_client
from krater.web.csrf import verify_csrf_token
from krater.web.deps import require_admin
from krater.web.flash import flash
from krater.web.forms import PostedForm
from krater.web.templates import templates

router = APIRouter()


def _dollars(raw: str, field: str) -> Decimal | None:
    """A dollar field, or `None` when it's blank."""
    text = raw.strip().lstrip("$")
    if not text:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal("nan")
    if not value.is_finite() or not 0 < value <= 1000:
        raise ValidationFailed({field: "Enter an amount in dollars, such as 0.50."})
    return value


def _page(
    request: Request,
    db_session: Session,
    actor: Actor,
    weave_client: WeaveClient,
    *,
    errors: dict[str, str] | None = None,
    posted: dict | None = None,
    refused: dict[str, str] | None = None,
    status_code: int = 200,
):
    settings = get_settings()
    project = admin_tests.project_of(db_session, actor)
    recent = admin_tests.recent(db_session, actor)
    cap_cents = hourly_cap_cents(project, settings) if project else settings.compute_max_hourly_cost_cents
    return templates.TemplateResponse(
        request,
        "admin/compute_tests.html",
        {
            "rows": [
                {
                    "target": target,
                    "last": admin_tests.last_of(db_session, actor, target),
                    "stopped": admin_tests.stopped(db_session, target),
                    "refused": (refused or {}).get(target.key),
                }
                for target in admin_tests.targets()
            ],
            "recent": recent,
            "names": people.names(weave_client, {job.project.submitter for job in recent}),
            "project": project,
            "remaining_cents": budget.remaining_cents(db_session, project)
            if project
            else settings.compute_test_budget_cents,
            "budget_cents": settings.compute_test_budget_cents,
            "cap_cents": cap_cents,
            "default_max_cents": min(cap_cents, admin_tests.DEFAULT_MAX_MICROUSD // MICROUSD_PER_CENT),
            "gpus": gpus.names(),
            "has_ssh_key": bool(ssh_keys.authorized_keys_for(db_session, actor.user.id)),
            "halted": compute_halt.current(db_session),
            "limits": admin_tests,
            "errors": errors or {},
            "posted": posted or {},
        },
        status_code=status_code,
    )


@router.get("/admin/compute/tests")
def compute_tests_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
):
    return _page(request, db_session, actor, weave_client)


@router.post("/admin/compute/tests", dependencies=[Depends(verify_csrf_token)])
def launch_compute_tests(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    registry: Annotated[Registry, Depends(get_registry)],
    form: PostedForm,
):
    """Queue the ticked tests, one row's (`only`), or with `all` every one."""
    posted = {key: str(form.get(key, "")) for key in ("gpu", "max", "max_spend")}
    if form.get("only"):
        keys = [str(form["only"])]
    elif form.get("all"):
        keys = [target.key for target in admin_tests.targets()]
    else:
        keys = [str(key) for key in form.getlist("target")]
    posted["targets"] = keys
    try:
        price, spend = _dollars(posted["max"], "max"), _dollars(posted["max_spend"], "max_spend")
        results = admin_tests.launch(
            db_session,
            actor,
            weave_client,
            keys=keys,
            now=datetime.now(UTC),
            max_microusd=usd_to_microusd(price) if price is not None else None,
            max_spend_cents=int(spend * 100) if spend is not None else admin_tests.DEFAULT_SPEND_CAP_CENTS,
            gpu_name=posted["gpu"] or None,
            registry=registry,
        )
    except ValidationFailed as exc:
        db_session.rollback()
        return _page(request, db_session, actor, weave_client, errors=exc.errors, posted=posted, status_code=422)
    except InvalidState as exc:
        db_session.rollback()
        errors = {"form": exc.message}
        return _page(request, db_session, actor, weave_client, errors=errors, posted=posted, status_code=409)
    queued = [each.job for each in results if each.job is not None]
    refused = {each.target.key: each.refused for each in results if each.job is None}
    if not queued:
        db_session.rollback()
        errors = {"form": "Nothing was queued. The rows below say why."}
        return _page(
            request, db_session, actor, weave_client, errors=errors, posted=posted, refused=refused, status_code=422
        )
    db_session.commit()
    if refused:
        # A redirect here too: reloading an answer to this form would rent the others again.
        flash(request, f"{len(queued)} of {len(results)} tests queued.", "success")
        for each in results:
            if each.job is None:
                flash(request, f"{each.target.title}: {each.refused}", "error")
    elif len(queued) == 1:
        flash(request, "Test queued.", "success")
        return RedirectResponse(f"/projects/{queued[0].project_id}/compute/{queued[0].id}", status_code=303)
    else:
        flash(request, f"{len(queued)} tests queued.", "success")
    return RedirectResponse("/admin/compute/tests", status_code=303)


__all__ = ["router"]
