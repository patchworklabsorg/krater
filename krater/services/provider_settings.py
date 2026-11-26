"""What admins set for each compute provider (`ComputeProviderSettings`), edited on `/admin/compute`.

- **Its own stop switch**, with the global switch's two modes (`compute_halt`): a regular stop saves work first, an
  emergency one stops at once. It stops only that provider's machines; the global switch still stops everything.
- **The price multiplier.** A provider's prices count against a project's budget at this multiple of its own
  (`krater.providers.pricing.budget_offer`), so an admin can make credits Krater got for free cheap to use: at 0.2x a
  $1.00/h machine costs the budget $0.20/h. A rental keeps the multiplier it was rented at. A provider that takes bids
  (Vast) stays at 1.00x: its bids, bid raises and outbid checks are in its own dollars.
- **Its own transfer price cap**, in place of the global one, for a provider whose data transfer prices are far from
  Vast's hosts'. Blank uses the global cap.

A provider without a row has the defaults. Every change needs an admin and a reason, and writes an `AuditEvent`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from krater import providers
from krater.models import ComputeProviderSettings
from krater.models.compute_settings import MULTIPLIER_MAX_BP, MULTIPLIER_MIN_BP, MULTIPLIER_ONE_BP
from krater.services import audit
from krater.services.actor import Actor
from krater.services.compute_halt import STOP_EMERGENCY, STOP_MODES, STOP_REGULAR
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed

AUDIT_UPDATE = "compute_provider_settings_changed"
AUDIT_PAUSE = "compute_provider_paused"
AUDIT_RESUME = "compute_provider_resumed"

#: The most a provider's own transfer cap may be, micro-dollars per GB ($1,000/TB).
TRANSFER_CAP_MAX = 1_000_000


@dataclass(frozen=True)
class ProviderSettings:
    """One provider's settings, with the defaults filled in."""

    provider: str
    price_multiplier_bp: int = MULTIPLIER_ONE_BP
    transfer_cap_microusd_per_gb: int | None = None
    max_concurrent_per_project: int | None = None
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
        paused_at=row.paused_at,
        paused_mode=row.paused_mode,
        paused_reason=row.paused_reason,
    )


def transfer_cap(session: Session, provider: str, global_cap: int | None) -> int | None:
    """The transfer price cap for `provider`: its own when set, else `global_cap` (the project's policy)."""
    own = get(session, provider).transfer_cap_microusd_per_gb
    return own if own is not None else global_cap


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
) -> None:
    """Set `provider`'s multiplier and its own transfer cap (`None`: the global one). New rentals use them; machines
    already rented keep the multiplier they were rented at."""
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
    if errors:
        raise ValidationFailed(errors)
    row = _row(session, provider)
    before = {"price_multiplier_bp": row.price_multiplier_bp, "transfer_cap": row.transfer_cap_microusd_per_gb}
    after = {"price_multiplier_bp": price_multiplier_bp, "transfer_cap": transfer_cap_microusd_per_gb}
    if before == after:
        return
    row.price_multiplier_bp = price_multiplier_bp
    row.transfer_cap_microusd_per_gb = transfer_cap_microusd_per_gb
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


__all__ = [
    "AUDIT_PAUSE",
    "AUDIT_RESUME",
    "AUDIT_UPDATE",
    "ProviderSettings",
    "format_multiplier",
    "get",
    "multiplier_text",
    "parse_multiplier",
    "pause",
    "resume",
    "transfer_cap",
    "update",
]
