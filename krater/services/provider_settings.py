"""What admins set for each compute provider (`ComputeProviderSettings`), edited on `/admin/compute`.

- **Its own stop switch**, with the global switch's two modes (`compute_halt`): a regular stop saves work first, an
  emergency one stops at once. It stops only that provider's machines; the global switch still stops everything.
- **The price multiplier.** A provider's prices count against a project's budget at this multiple of its own
  (`krater.providers.pricing.budget_offer`), so an admin can make credits Krater got for free cheap to use: at 0.2x a
  $1.00/h machine costs the budget $0.20/h. A rental keeps the multiplier it was rented at. A provider that takes bids
  (Vast) stays at 1.00x: its bids, bid raises and outbid checks are in its own dollars.
- **Its own transfer price cap**, in place of the global one, for a provider whose data transfer prices are far from
  Vast's hosts'. Blank uses the global cap.
- **The fixed price** of an hour of one machine, for a provider that has one (`ProviderInfo.machine_hour_microusd`:
  partner compute). A queued job starts at the price of the day; a running one keeps the price it started at.
- **The longest max runtime** its jobs may ask for.

A provider without a row has the defaults. Every change needs an admin and a reason, and writes an `AuditEvent`.

Which providers a project's jobs may use (`allowed_for`, `choices`, `resolve`): every enabled provider whose gates the
project passes, narrowed by the project's own list when an admin set one (`ProjectComputeSettings.allowed_providers`).
Approving a proposal gives the project a list: what the approver chose (`choose_at_approval`), or else an empty one
(`start_without_choice`), so it runs nothing until a reviewer or admin chooses (`choose_later`). After that only an
admin changes it (`set_allowed`). A project approved before that rule
(Jan 1, 2027) keeps having none.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import relays
from krater.config import Settings, get_settings
from krater.models import ComputeProviderSettings, OspoolGrant, Project, ProjectComputeSettings, ProjectStatus
from krater.models.compute_settings import MULTIPLIER_MAX_BP, MULTIPLIER_MIN_BP, MULTIPLIER_ONE_BP
from krater.providers.pricing import multiply_microusd
from krater.services import audit, grants, quilt_events, teams
from krater.services.actor import Actor
from krater.services.compute_halt import STOP_EMERGENCY, STOP_MODES, STOP_REGULAR
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed

AUDIT_UPDATE = "compute_provider_settings_changed"
AUDIT_PAUSE = "compute_provider_paused"
AUDIT_RESUME = "compute_provider_resumed"
AUDIT_ALLOWED = quilt_events.AUDIT_PROVIDERS_CHANGED

#: The most a provider's own transfer cap may be, micro-dollars per GB ($1,000/TB).
TRANSFER_CAP_MAX = 1_000_000

#: The highest limit on one project's jobs at once on a provider.
MAX_CONCURRENT = 1000

#: The most machines of one cluster job anywhere (`clusterMost` in runner/cluster.go).
CLUSTER_MOST = 64

#: The highest fixed price of a machine, micro-dollars per hour ($100), and the longest max runtime (a year).
MACHINE_HOUR_MAX = 100_000_000
RUNTIME_MAX_MINUTES = 365 * 24 * 60

#: The limits of shells in jobs (`krater.compute.job_shell`), what each is, and the most of it.
SHELL_LIMITS = {
    "shell_minutes": ("minutes", 8 * 60),
    "shell_idle_minutes": ("minutes", 60),
    "shell_max_mb": ("MB", 100 * 1024),
}

#: What `update` gets for a setting that the request leaves as it is.
UNCHANGED = object()

LEND_MOST = 256

#: After how many minutes without a poll admins hear of a machine: the default, the least and the most.
SILENT_ALERT_MINUTES = 15
SILENT_ALERT_LEAST = 10
SILENT_ALERT_MOST = 24 * 60

RELAY_SHARES_HINT = f"Enter 2 to {relays.MOST} whole numbers from 0 to 100, such as 70, 30, and not all 0."


@dataclass(frozen=True)
class ProviderSettings:
    """One provider's settings, with the defaults filled in."""

    provider: str
    price_multiplier_bp: int = MULTIPLIER_ONE_BP
    transfer_cap_microusd_per_gb: int | None = None
    max_concurrent_per_project: int | None = None
    machine_hour_microusd: int | None = None
    max_runtime_minutes: int | None = None
    max_cluster_machines: int | None = None
    cluster_holds_machines: bool = True
    cluster_stops_to_replace: bool = True
    cluster_stops_to_start: bool = False
    cluster_wait_is_free: bool = False
    relay_shares: list[int] | None = None
    share_port: int | None = None
    share_copies: int | None = None
    lend_most: int | None = None
    lend_keep: int | None = None
    silent_alert_minutes: int | None = None
    shells: bool = False
    shell_minutes: int | None = None
    shell_idle_minutes: int | None = None
    shell_max_mb: int | None = None
    paused_at: datetime | None = None
    paused_mode: str | None = None
    paused_reason: str | None = None

    @property
    def paused(self) -> bool:
        return self.paused_at is not None

    @property
    def multiplier(self) -> Decimal:
        return Decimal(self.price_multiplier_bp) / MULTIPLIER_ONE_BP

    @property
    def multiplied(self) -> bool:
        return self.price_multiplier_bp != MULTIPLIER_ONE_BP


def get(session: Session, provider: str) -> ProviderSettings:
    row = session.get(ComputeProviderSettings, provider)
    if row is None:
        return ProviderSettings(provider=provider)
    return ProviderSettings(
        provider=provider,
        price_multiplier_bp=row.price_multiplier_bp,
        transfer_cap_microusd_per_gb=row.transfer_cap_microusd_per_gb,
        max_concurrent_per_project=row.max_concurrent_per_project,
        machine_hour_microusd=row.machine_hour_microusd,
        max_runtime_minutes=row.max_runtime_minutes,
        max_cluster_machines=row.max_cluster_machines,
        cluster_holds_machines=row.cluster_holds_machines,
        cluster_stops_to_replace=row.cluster_stops_to_replace,
        cluster_stops_to_start=row.cluster_stops_to_start,
        cluster_wait_is_free=row.cluster_wait_is_free,
        relay_shares=row.relay_shares,
        share_port=row.share_port,
        share_copies=row.share_copies,
        lend_most=row.lend_most,
        lend_keep=row.lend_keep,
        silent_alert_minutes=row.silent_alert_minutes,
        shells=row.shells,
        **{name: getattr(row, name) for name in SHELL_LIMITS},
        paused_at=row.paused_at,
        paused_mode=row.paused_mode,
        paused_reason=row.paused_reason,
    )


def transfer_cap(session: Session, provider: str, global_cap: int | None) -> int | None:
    """The transfer price cap for `provider`: its own when set, else `global_cap` (the project's policy)."""
    own = get(session, provider).transfer_cap_microusd_per_gb
    return own if own is not None else global_cap


def machine_price(session: Session, provider: str) -> int | None:
    """The provider's own fixed price of an hour of one machine, or `None` when its machines have their own prices."""
    info = providers.info(provider)
    if info is None or info.machine_hour_microusd is None:
        return None
    own = get(session, provider).machine_hour_microusd
    return own if own is not None else info.machine_hour_microusd


def machine_rate(session: Session, provider: str) -> int | None:
    """`machine_price` as a budget counts it: times the provider's multiplier, as every offer's price is."""
    price = machine_price(session, provider)
    return None if price is None else multiply_microusd(price, get(session, provider).price_multiplier_bp)


def max_runtime(session: Session | None, provider: str) -> int:
    """The longest max runtime, in minutes, a job on `provider` may ask for."""
    own = get(session, provider).max_runtime_minutes if session is not None else None
    if own is not None:
        return own
    info = providers.info(provider)
    return info.max_runtime_minutes if info is not None else providers.DEFAULT_MAX_RUNTIME_MINUTES


def max_cluster_machines(session: Session | None, provider: str) -> int | None:
    """The most machines one job on `provider` may have at once, or `None` when it runs no cluster jobs."""
    info = providers.info(provider)
    if info is None or not info.clusters or session is None:
        return None
    return get(session, provider).max_cluster_machines


def silent_alert_minutes(session: Session) -> int:
    """After how many minutes without a poll admins hear of a partner's machine."""
    return get(session, "partner").silent_alert_minutes or SILENT_ALERT_MINUTES


def runtime_text(minutes: int) -> str:
    """A longest runtime for people: "30 days", "36 hours", "90 minutes"."""
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if minutes % size == 0 and (minutes >= 2 * size or size == 1):
            return f"{minutes // size} {unit}" + ("" if minutes == size else "s")
    raise AssertionError("every whole number of minutes is a number of minutes")


def multiplier_text(settings: ProviderSettings, title: str) -> str | None:
    """What members are told when a provider's prices aren't counted at their own: "Azure prices are counted at 0.2x
    of Azure's own price." `None` at 1.00x."""
    if not settings.multiplied:
        return None
    return f"{title} prices are counted at {format_multiplier(settings.price_multiplier_bp)}× of {title}'s own price."


def format_multiplier(bp: int) -> str:
    """Basis points as the multiplier admins type: 2000 is "0.2", 10000 "1", 12500 "1.25"."""
    text = f"{Decimal(bp) / MULTIPLIER_ONE_BP:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def parse_multiplier(text: str) -> int:
    """ "0.2" as 2000 basis points. Refuses anything outside 0.01 to 10, or finer than a basis point."""
    try:
        value = Decimal(text.strip())
    except (InvalidOperation, AttributeError):
        raise ValidationFailed({"price_multiplier": "Enter a number, like 0.2."}) from None
    bp = value * MULTIPLIER_ONE_BP
    if bp != bp.to_integral_value() or not (MULTIPLIER_MIN_BP <= bp <= MULTIPLIER_MAX_BP):
        raise ValidationFailed({"price_multiplier": "Enter a multiplier from 0.01 to 10, to at most four decimals."})
    return int(bp)


def _require(actor: Actor, provider: str, reason: str) -> tuple[providers.ProviderInfo, str]:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change a provider's settings.")
    info = providers.registered().get(provider)
    if info is None:
        raise ValidationFailed({"provider": f"No provider is called {provider!r}."})
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    return info, reason.strip()


def _row(session: Session, provider: str) -> ComputeProviderSettings:
    row = session.get(ComputeProviderSettings, provider)
    if row is None:
        row = ComputeProviderSettings(provider=provider, price_multiplier_bp=MULTIPLIER_ONE_BP)
        session.add(row)
    return row


def update(
    session: Session,
    actor: Actor,
    provider: str,
    *,
    price_multiplier_bp: int,
    transfer_cap_microusd_per_gb: int | None,
    reason: str,
    max_concurrent_per_project=UNCHANGED,
    machine_hour_microusd=UNCHANGED,
    max_runtime_minutes=UNCHANGED,
    max_cluster_machines=UNCHANGED,
    cluster_holds_machines=UNCHANGED,
    cluster_stops_to_replace=UNCHANGED,
    cluster_stops_to_start=UNCHANGED,
    cluster_wait_is_free=UNCHANGED,
    relay_shares=UNCHANGED,
    share_port=UNCHANGED,
    share_copies=UNCHANGED,
    lend_most=UNCHANGED,
    lend_keep=UNCHANGED,
    silent_alert_minutes=UNCHANGED,
    shells=UNCHANGED,
    shell_limits: Mapping[str, int | None] | None = None,
) -> None:
    """Set `provider`'s multiplier and its own transfer cap (`None`: the global one). When given, also its limit on one
    project's jobs at once (`None`: none), its fixed price, its longest max runtime (`None`: the defaults), the most
    machines of one job (`None`: no cluster jobs), what Krater may do for a cluster (docs/compute/clusters.md "The
    queue"), each relay server's share of the jobs (`None`: all use the first), the port on which its machines pass
    models on to each other (`None`: they don't), how many of them keep a model that no job uses (`None`: one), how many
    machines Krater lends to staging by itself (`None`: none) and keeps free here (`krater.partner.loans`), after how
    many minutes without a poll admins hear of a machine (`None`: `SILENT_ALERT_MINUTES`), whether its jobs may have a
    shell, and `SHELL_LIMITS` (`None`: the default). New rentals use them; machines already rented keep the price and
    the multiplier they were rented at."""
    info, reason = _require(actor, provider, reason)
    errors: dict[str, str] = {}
    if not (MULTIPLIER_MIN_BP <= price_multiplier_bp <= MULTIPLIER_MAX_BP):
        errors["price_multiplier"] = "Enter a multiplier from 0.01 to 10."
    elif info.capabilities.bids and price_multiplier_bp != MULTIPLIER_ONE_BP:
        errors["price_multiplier"] = (
            f"{info.title} takes bids in its own dollars, so its prices stay at 1× of its own for now."
        )
    if transfer_cap_microusd_per_gb is not None and not (0 <= transfer_cap_microusd_per_gb <= TRANSFER_CAP_MAX):
        errors["transfer_cap"] = "Enter a cap from $0 to $1,000 per TB, or leave it blank for the global cap."
    concurrent_set = max_concurrent_per_project is not UNCHANGED and max_concurrent_per_project is not None
    if concurrent_set and not (1 <= max_concurrent_per_project <= MAX_CONCURRENT):
        errors["max_concurrent"] = f"Enter a whole number from 1 to {MAX_CONCURRENT}, or leave it blank for none."
    if machine_hour_microusd is not UNCHANGED and machine_hour_microusd is not None:
        if info.machine_hour_microusd is None:
            errors["machine_hour"] = f"{info.title}'s machines have their own prices."
        elif not 1 <= machine_hour_microusd <= MACHINE_HOUR_MAX:
            errors["machine_hour"] = "Enter a price above $0 and up to $100 an hour, or leave it blank."
    runtime_set = max_runtime_minutes is not UNCHANGED and max_runtime_minutes is not None
    if runtime_set and not 1 <= max_runtime_minutes <= RUNTIME_MAX_MINUTES:
        errors["max_runtime"] = "Enter a longest runtime of up to 365 days, or leave it blank."
    clusters_set = max_cluster_machines is not UNCHANGED and max_cluster_machines is not None
    if clusters_set and not info.clusters:
        errors["max_cluster_machines"] = f"{info.title} runs each job on one machine."
    elif clusters_set and not 2 <= max_cluster_machines <= CLUSTER_MOST:
        errors["max_cluster_machines"] = f"Enter a whole number from 2 to {CLUSTER_MOST}, or leave it blank for none."
    if relay_shares is not UNCHANGED and relay_shares is not None:
        if not info.relay:
            errors["relay_shares"] = f"{info.title}'s jobs use no relay."
        elif not relays.fine(relay_shares):
            errors["relay_shares"] = RELAY_SHARES_HINT
    if share_port is not UNCHANGED and share_port is not None:
        if not info.relay:
            errors["share_port"] = f"{info.title}'s machines can't pass models on to each other."
        elif not 1024 <= share_port <= 65535:
            errors["share_port"] = "Enter a port from 1024 to 65535, or leave it blank to turn this off."
    if share_copies is not UNCHANGED and share_copies is not None:
        if not info.relay:
            errors["share_copies"] = f"{info.title}'s machines can't pass models on to each other."
        elif not 1 <= share_copies <= 64:
            errors["share_copies"] = "Enter a whole number from 1 to 64, or leave it blank for 1."
    for name, value in {"lend_most": lend_most, "lend_keep": lend_keep}.items():
        if value is UNCHANGED or value is None:
            continue
        if not info.clusters:
            errors[name] = f"{info.title}'s machines can't be lent."
        elif not 0 <= value <= LEND_MOST:
            errors[name] = f"Enter a whole number from 0 to {LEND_MOST}, or leave it blank."
    if silent_alert_minutes is not UNCHANGED and silent_alert_minutes is not None:
        if not info.relay:
            errors["silent_alert_minutes"] = f"{info.title}'s machines don't poll Krater."
        elif not SILENT_ALERT_LEAST <= silent_alert_minutes <= SILENT_ALERT_MOST:
            errors["silent_alert_minutes"] = (
                f"Enter {SILENT_ALERT_LEAST} to {SILENT_ALERT_MOST} minutes, or leave it blank for "
                f"{SILENT_ALERT_MINUTES}."
            )
    if shells is not UNCHANGED and shells and not info.shells:
        errors["shells"] = f"{info.title}'s jobs can't have a shell."
    shell_limits = dict(shell_limits or {})
    for name, value in shell_limits.items():
        what, most = SHELL_LIMITS[name]
        if value is not None and not 1 <= value <= most:
            errors[name] = f"Enter 1 to {most:,} {what}, or leave it blank."
    if errors:
        raise ValidationFailed(errors)
    row = _row(session, provider)
    before = {"price_multiplier_bp": row.price_multiplier_bp, "transfer_cap": row.transfer_cap_microusd_per_gb}
    after = {"price_multiplier_bp": price_multiplier_bp, "transfer_cap": transfer_cap_microusd_per_gb}
    own = {
        "max_concurrent_per_project": max_concurrent_per_project,
        "machine_hour_microusd": machine_hour_microusd,
        "max_runtime_minutes": max_runtime_minutes,
        "max_cluster_machines": max_cluster_machines,
        "cluster_holds_machines": cluster_holds_machines,
        "cluster_stops_to_replace": cluster_stops_to_replace,
        "cluster_stops_to_start": cluster_stops_to_start,
        "cluster_wait_is_free": cluster_wait_is_free,
        "relay_shares": relay_shares,
        "share_port": share_port,
        "share_copies": share_copies,
        "lend_most": lend_most,
        "lend_keep": lend_keep,
        "silent_alert_minutes": silent_alert_minutes,
        "shells": shells,
        **shell_limits,
    }
    for name, value in own.items():
        if value is not UNCHANGED:
            before[name], after[name] = getattr(row, name), value
    if before == after:
        return
    row.price_multiplier_bp = price_multiplier_bp
    row.transfer_cap_microusd_per_gb = transfer_cap_microusd_per_gb
    for name, value in own.items():
        if value is not UNCHANGED:
            setattr(row, name, value)
    row.updated_by_id = actor.user.id
    audit.record(
        session, actor, AUDIT_UPDATE, payload={"provider": provider, "before": before, "after": after}, reason=reason
    )
    session.flush()


def pause(
    session: Session, actor: Actor, provider: str, *, reason: str, now: datetime, mode: str = STOP_REGULAR
) -> None:
    """Stop `provider` alone. The scheduler's next pass stops its running machines (saving first for a regular stop)
    and rents nothing there. An emergency stop while a regular one holds makes it an emergency stop."""
    _, reason = _require(actor, provider, reason)
    if mode not in STOP_MODES:
        raise ValidationFailed({"mode": "Choose a regular or an emergency stop."})
    row = _row(session, provider)
    if row.paused_at is not None:
        if mode == STOP_EMERGENCY and row.paused_mode == STOP_REGULAR:
            row.paused_mode = STOP_EMERGENCY
            audit.record(
                session,
                actor,
                AUDIT_PAUSE,
                payload={"provider": provider, "mode": mode, "escalated": True},
                reason=reason,
            )
            session.flush()
            return
        raise InvalidState(f"{providers.registered()[provider].title} is already stopped.")
    row.paused_at, row.paused_mode, row.paused_reason, row.updated_by_id = now, mode, reason, actor.user.id
    audit.record(session, actor, AUDIT_PAUSE, payload={"provider": provider, "mode": mode}, reason=reason)
    session.flush()


def resume(session: Session, actor: Actor, provider: str, *, reason: str, now: datetime) -> None:
    _, reason = _require(actor, provider, reason)
    row = session.get(ComputeProviderSettings, provider)
    if row is None or row.paused_at is None:
        raise InvalidState(f"{providers.registered()[provider].title} isn't stopped.")
    stopped_for = now - row.paused_at
    row.paused_at, row.paused_mode, row.paused_reason, row.updated_by_id = None, None, None, actor.user.id
    audit.record(
        session,
        actor,
        AUDIT_RESUME,
        payload={"provider": provider, "stopped_minutes": int(stopped_for.total_seconds() // 60)},
        reason=reason,
    )
    session.flush()


# -- Which providers a project may use ---------------------------------------------------------------------------


def allowed_for(session: Session, project: Project) -> list[str] | None:
    """The providers an admin allowed `project`'s jobs on, or `None` for every enabled one."""
    row = session.get(ProjectComputeSettings, project.id)
    return list(row.allowed_providers) if row is not None and row.allowed_providers is not None else None


def set_allowed(session: Session, actor: Actor, project: Project, names: list[str] | None, *, reason: str) -> None:
    """Limit `project`'s jobs to the providers `names` (`None`: every enabled provider). Names must be registered;
    an empty list lets the project run nothing. Admin only, with a reason."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change which providers a project uses.")
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    if names is not None:
        unknown = [name for name in names if providers.info(name) is None]
        if unknown:
            raise ValidationFailed({"allowed_providers": f"No provider is called {', '.join(map(repr, unknown))}."})
    _save_allowed(session, actor, project, names, reason=reason.strip())


def _chosen(session: Session, project: Project) -> bool:
    """Whether anybody chose `project`'s providers (`quilt_events.providers_chosen`)."""
    return bool(session.scalar(sa.select(quilt_events.providers_chosen()).where(Project.id == project.id)))


def _save_allowed(session: Session, actor: Actor, project: Project, names: list[str] | None, *, reason: str) -> None:
    """Store `names` as `project`'s list, with an audit event. The caller checked who may do that, and the names."""
    names = None if names is None else sorted(set(names))
    # The lock that `quilt_events.sync_project` takes, before any write here: the spend loop could deadlock with it.
    session.refresh(project, with_for_update=True)
    row = session.get(ProjectComputeSettings, project.id, populate_existing=True)
    before = allowed_for(session, project)
    # An empty list on a project that waits for a choice is one: it turns the project off.
    if before == names and (names != [] or _chosen(session, project)):
        return
    if row is None:
        row = ProjectComputeSettings(project_id=project.id)
        session.add(row)
    row.allowed_providers = names
    row.updated_by_id = actor.user.id
    audit.record(
        session,
        actor,
        AUDIT_ALLOWED,
        project=project,
        payload={"before": before, "after": names},
        reason=reason,
    )
    # Quilt sets cash aside only for a project that may use a cash provider.
    quilt_events.sync_project(session, project)


#: The reasons on the audit events of a choice made with an approval, or for a project approved without one: neither
#: form asks for a reason.
CHOSEN_AT_APPROVAL = "Chosen with the approval."
CHOSEN_LATER = "Chosen after the approval, which chose nothing."


def offered_at_approval(session: Session, project: Project, *, settings: Settings | None = None) -> list[str]:
    """The providers to offer whoever approves `project`'s proposal, by name: the enabled ones, and any that is
    already on its list. Empty when there is nothing to choose: compute is off, or a partner grant funds the project."""
    enabled = [info.name for info in providers.enabled(settings or get_settings())]
    if not enabled or grants.partner_funded(session, project):
        return []
    return enabled + [name for name in allowed_for(session, project) or [] if name not in enabled]


def check_choice(actor: Actor, names: list[str] | None) -> None:
    """Refuse a reviewer's or admin's choice that can't stand, before anything is written. `None` is no choice."""
    if names is None:
        return
    if not (actor.is_reviewer or actor.is_admin):
        raise NotAllowed("Only a reviewer or an admin may choose where a project's jobs run.")
    if not names:
        raise ValidationFailed({"compute_providers": "Choose at least one place where its jobs may run."})
    if any(providers.info(name) is None for name in names):
        raise ValidationFailed({"compute_providers": "Choose from the places in the list."})


def choose_at_approval(session: Session, actor: Actor, project: Project, names: list[str] | None) -> None:
    """Save the choice made with an approval. At once, also while the approval policy waits for more approvals: nothing
    runs before the project is approved. Of several approvals, the last one's choice counts."""
    check_choice(actor, names)
    if names is not None:
        _save_allowed(session, actor, project, names, reason=CHOSEN_AT_APPROVAL)


def choose_later(session: Session, actor: Actor, project: Project, names: list[str]) -> None:
    """Choose where an approved project's jobs run when its approval chose nothing, as one from Slack does. A reviewer
    or admin, not on the project's team. Only while nobody has chosen: after that it takes `set_allowed`."""
    check_choice(actor, names)
    if teams.has_conflict(project, actor.user.id):
        raise NotAllowed("You can't choose for your own project: you lead it, or are on or invited to its team.")
    session.refresh(project, with_for_update=True)
    session.get(ProjectComputeSettings, project.id, populate_existing=True)
    if not needs_source(session, project):
        raise InvalidState("This project isn't waiting for that choice any more. An admin can change it.")
    _save_allowed(session, actor, project, names, reason=CHOSEN_LATER)


def start_without_choice(session: Session, project: Project) -> None:
    """Give a project whose proposal is being approved an empty list, unless it has one: it has nowhere to run
    jobs until a reviewer or admin chooses. Nobody's choice, so no audit event. The caller holds the project's lock."""
    row = session.get(ProjectComputeSettings, project.id, populate_existing=True)
    if row is None:
        row = ProjectComputeSettings(project_id=project.id)
        session.add(row)
    if row.allowed_providers is None:
        row.allowed_providers = []
    session.flush()


def without_source(session: Session, *, settings: Settings | None = None) -> list[Project]:
    """The approved projects that can't run a job until a reviewer or admin chooses where, oldest project first.
    Not those that an admin gave an empty list: that is a decision. None while compute is off."""
    if not providers.enabled(settings or get_settings()):
        return []
    return list(
        session.scalars(
            sa.select(Project)
            .join(ProjectComputeSettings, ProjectComputeSettings.project_id == Project.id)
            .where(
                Project.status == ProjectStatus.APPROVED,
                Project.admin_test.is_(False),
                ProjectComputeSettings.allowed_providers == [],
                ~quilt_events.providers_chosen(),
                ~sa.exists().where(OspoolGrant.project_id == Project.id),
            )
            .order_by(Project.created_at, Project.id)
        )
    )


def needs_source(session: Session, project: Project, *, settings: Settings | None = None) -> bool:
    """Whether `project` is one of `without_source`."""
    return (
        project.status is ProjectStatus.APPROVED
        and not project.admin_test
        and allowed_for(session, project) == []
        and bool(providers.enabled(settings or get_settings()))
        and not grants.partner_funded(session, project)
        and not _chosen(session, project)
    )


def allows(session: Session, project: Project, info: providers.ProviderInfo) -> bool:
    """Whether `project`'s list lets it use `info`. An `opt_in` provider needs the list to name it."""
    allowed = allowed_for(session, project)
    return project.admin_test or (not info.opt_in if allowed is None else info.name in allowed)


def lets_cluster(session: Session, project: Project, info: providers.ProviderInfo, machines: int) -> str | None:
    """Why a cluster of `project` may not start on `info` now, for its page, or None. An admin may have changed the
    settings since it was queued."""
    most = max_cluster_machines(session, info.name)
    if most is None:
        return "Waiting: an admin turned off jobs on several machines. It can start once they are on again."
    if machines > most:
        return f"Waiting: an admin now allows a job {most} machines at most, and this one needs {machines}."
    if not allows(session, project, info):
        title = info.title_for(session, project)
        return f"Waiting: the project may not use {title} any more. It can start once an admin allows it again."
    return None


@dataclass(frozen=True)
class Choice:
    """An enabled provider, and why `project` may not use it (`None`: it may)."""

    info: providers.ProviderInfo
    title: str
    refused: str | None

    @property
    def name(self) -> str:
        return self.info.name


#: Members never read about a provider that their project may not use, so this names none.
NOWHERE = "This project has nowhere to run jobs yet. Ask a reviewer or a Krater admin about it."


def choices(
    session: Session, weave_client: object, project: Project, *, settings: Settings | None = None
) -> list[Choice]:
    """Every enabled provider, in the order configured, with what stops `project` using it: the project's allowed
    list (an `opt_in` provider needs the project's own list to name it), then the provider's own gates
    (`ProviderInfo.gates`)."""
    # An admin's test project may use every provider: trying each one is what it's for (`krater.services.admin_tests`).
    allowed = [info.name for info in providers.enabled(settings or get_settings())] if project.admin_test else None
    if allowed is None:
        allowed = allowed_for(session, project)
    found = []
    for info in providers.enabled(settings or get_settings()):
        title = info.title_for(session, project)
        refused = None
        if allowed is not None and info.name not in allowed:
            refused = f"This project's jobs can't run on {title}. An admin chooses which providers it may use."
        elif allowed is None and info.opt_in:
            refused = f"This project's jobs can't run on {title} until an admin turns it on for the project."
        elif info.gates is not None:
            refused = info.gates(session, weave_client, project)
        found.append(Choice(info=info, title=title, refused=refused))
    return found


def usable(
    session: Session, weave_client: object, project: Project, *, settings: Settings | None = None
) -> list[Choice]:
    """The `choices` that `project` may use: the only ones the job form shows."""
    return [each for each in choices(session, weave_client, project, settings=settings) if each.refused is None]


def resolve(
    session: Session,
    weave_client: object,
    project: Project,
    requested: str | None,
    *,
    settings: Settings | None = None,
) -> providers.ProviderInfo | None:
    """The provider a job for `project` runs on: `requested`, or the only one the project may use. Raises
    `ValidationFailed` (on `provider`) when the request names one it may not use, or names none while it may use
    several. `None` when Krater Compute is off."""
    found = choices(session, weave_client, project, settings=settings)
    if not found:
        return None
    if requested:
        match = next((c for c in found if c.name == requested), None)
        if match is None:
            names = ", ".join(c.name for c in found if c.refused is None) or "another provider"
            raise ValidationFailed({"provider": f"Krater Compute doesn't run on {requested!r} here. Choose {names}."})
        if match.refused is not None:
            raise ValidationFailed({"provider": match.refused})
        return match.info
    usable = [c for c in found if c.refused is None]
    if len(usable) == 1:
        return usable[0].info
    if not usable:
        raise ValidationFailed({"provider": NOWHERE})
    names = ", ".join(c.name for c in usable)
    raise ValidationFailed({"provider": f"Choose where the job runs: {names}."})


__all__ = [
    "AUDIT_ALLOWED",
    "AUDIT_PAUSE",
    "AUDIT_RESUME",
    "AUDIT_UPDATE",
    "CHOSEN_AT_APPROVAL",
    "CHOSEN_LATER",
    "Choice",
    "ProviderSettings",
    "allowed_for",
    "choices",
    "format_multiplier",
    "get",
    "multiplier_text",
    "parse_multiplier",
    "pause",
    "resolve",
    "resume",
    "set_allowed",
    "transfer_cap",
    "update",
    "machine_price",
    "machine_rate",
    "lets_cluster",
    "max_cluster_machines",
    "max_runtime",
    "runtime_text",
    "usable",
]
