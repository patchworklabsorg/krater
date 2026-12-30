"""Telling admins that a partner's machine stopped polling, and that it is back (docs/compute/partner.md "A machine
that stops polling").

`krater.services.ops_alerts` calls it: `check` opens and clears one `OpsAlert` row for each machine, and `posts` puts
what changed into as few messages as possible. A row for each, so that a machine that has been away for days doesn't
hide the next one; one message, because a site's network or relay takes all its machines along.
`last_failed_at` is when the machine was last seen not to poll, for whatever reason, and `failures` is 1 while the last
check counted that against it.

No alert for a machine that:

- polled last with "not available": the partner paused it or uses it. The agent says the same when the machine has a
  fault (a lost GPU, a failed escape test, a relay that is away), so such a machine isn't reported either. One that is
  away because Krater lent it to staging still polls, so its silence counts;
- isn't approved, or whose site has ended;
- is outside its site's hours. Its silence counts from the start of the window.

Nor while Krater itself may be the cause: `check` needs to know since when agents could reach it
(`krater.services.network_watch.SteadyNetwork`).
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import OpsAlert, OpsAlertFailure, PartnerAssignment, PartnerMachine
from krater.partner.agent import ENDING_PHASES, polling
from krater.partner.loans import HOME
from krater.partner.sites import BusyTimes, Site, Sites, SitesError, current
from krater.services import provider_settings

logger = logging.getLogger(__name__)

KEY = "partner_silent"
_PREFIX = f"{KEY}:"
TITLE = "Partner machines stopped polling"

#: How long agents could reach Krater again before a silence counts. One that Krater refused tries again within 5
#: minutes.
SETTLE = timedelta(minutes=10)
#: Machines that went silent, or came back, this close to each other share a message: `ops_watch` runs every 5 minutes,
#: and some would be over the limit in one run and the others in the next.
TOGETHER = timedelta(minutes=5)
#: How long a machine must poll again before admins hear that it is back.
STEADY = timedelta(minutes=15)
#: One that went silent this often in a day comes and goes: its alert stays open until it was steady for longer.
FLAPS = 3
FLAP_WINDOW = timedelta(hours=24)
STEADY_AFTER_FLAPS = timedelta(hours=6)
#: Admins hear again this often while a machine stays silent: it costs nothing meanwhile.
RENOTIFY = timedelta(hours=24)
#: How many machines a message names for each site, or on their own.
SHOWN = 10

#: Each site's busy times, kept between the runs.
_busy = BusyTimes()


def is_key(key: str) -> bool:
    return key.startswith(_PREFIX)


def _key(machine_id: uuid.UUID) -> str:
    return f"{_PREFIX}{machine_id}"


def _like() -> sa.ColumnElement[bool]:
    return OpsAlert.key.startswith(_PREFIX, autoescape=True)


def jobs_at_last_poll(session: Session, machine_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """How many jobs each machine had when it last polled. Krater ends a job on a silent machine after 5 minutes, so
    the live ones don't say it."""
    return dict(
        session.execute(
            sa.select(PartnerAssignment.machine_id, sa.func.count())
            .join(PartnerMachine, PartnerMachine.id == PartnerAssignment.machine_id)
            .where(
                PartnerAssignment.machine_id.in_(list(machine_ids)),
                PartnerAssignment.agent_seen_at >= PartnerMachine.last_seen_at,
                PartnerAssignment.agent_phase.not_in(ENDING_PHASES),
                sa.or_(PartnerAssignment.ended_at.is_(None), PartnerAssignment.ended_at > PartnerMachine.last_seen_at),
            )
            .group_by(PartnerAssignment.machine_id)
        )
        .tuples()
        .all()
    )


def _sites(settings: Settings) -> Sites | None:
    """The sites whose machines are watched, or `None` when Krater can't tell. None at all on a staging whose machines
    are lent by production: each loan's end would look like a fault."""
    if "partner" not in settings.compute_provider_names or settings.compute_partner_use == "testing":
        return Sites()
    try:
        return current(settings.partner_sites_file)
    except SitesError as exc:
        logger.error("krater.partner_silence: %s", exc)
        return None


def _missed_for(machine: PartnerMachine, site: Site, busy: BusyTimes, now: datetime) -> timedelta | None:
    """How long `machine` has been silent while it should have polled, or `None`: it is away on purpose."""
    if not machine.available and machine.loan in (None, HOME):
        return None
    times, known = busy.get(site, now)
    if not known:
        return None
    # A window's span has its real start, also from before the period that is asked for.
    for opens, closes in site.open_spans(now - timedelta(days=1), now + timedelta(minutes=1), times):
        if opens <= now < closes:
            return now - max(machine.last_seen_at, opens)
    return None


def _steady_for(session: Session, key: str, now: datetime) -> timedelta:
    opened = session.scalar(
        sa.select(sa.func.count()).where(OpsAlertFailure.key == key, OpsAlertFailure.at >= now - FLAP_WINDOW)
    )
    return STEADY_AFTER_FLAPS if opened >= FLAPS else STEADY


def check(
    session: Session,
    settings: Settings,
    *,
    now: datetime,
    up_since: datetime | None,
    busy: BusyTimes | None = None,
) -> None:
    """Open and clear the machines' alerts. `up_since`: since when agents could reach Krater without a break, `None`
    when they can't, or nobody knows. The caller commits."""
    rows = {row.key: row for row in session.scalars(sa.select(OpsAlert).where(_like()).with_for_update())}
    machines = session.scalars(sa.select(PartnerMachine).order_by(PartnerMachine.id)).all()
    away = {_key(machine.id) for machine in machines if not polling(machine, now)}
    for key, row in rows.items():
        row.failures = 0
        # Also when it can't be counted against the machine now: it isn't back before it polled for a while.
        if row.opened_at is not None and key in away:
            row.last_failed_at = now
    sites = _sites(settings) if up_since is not None and now - up_since >= SETTLE else None
    if sites is None:
        session.flush()
        return
    limit = timedelta(minutes=provider_settings.silent_alert_minutes(session))
    late: list[tuple[PartnerMachine, timedelta]] = []
    back: list[OpsAlert] = []
    watched = set()
    for machine in machines:
        site = sites.get(machine.site_code)
        if site is None or site.ended or not machine.trusted:
            continue
        key = _key(machine.id)
        watched.add(key)
        row = rows.get(key)
        is_open = row is not None and row.opened_at is not None
        if key not in away:
            if is_open:
                back.append(row)
            continue
        missed = _missed_for(machine, site, busy or _busy, now)
        if missed is None:
            continue  # an open alert stays as it is: the machine isn't back
        if is_open:
            row.failures = 1
        elif missed >= limit - TOGETHER:
            late.append((machine, missed))
    if any(missed >= limit for _, missed in late):
        _open(session, rows, [machine for machine, _ in late], now)
    _clear(session, back, now)
    for key, row in rows.items():
        if key not in watched:  # taken out of use: no word that it is back
            row.opened_at = row.notified_at = None
    session.flush()


def _open(session: Session, rows: dict[str, OpsAlert], machines: list[PartnerMachine], now: datetime) -> None:
    jobs = jobs_at_last_poll(session, [machine.id for machine in machines])
    for machine in machines:
        key = _key(machine.id)
        row = rows.get(key)
        if row is None:
            row = OpsAlert(key=key)
            session.add(row)
        row.failures = 1
        row.message = (
            f"{machine.name}: no poll since {_at(machine.last_seen_at)}. {_jobs_text(jobs.get(machine.id, 0))}"
        )
        # A cleared post that Slack refused is out of date now.
        row.opened_at, row.first_failed_at, row.last_failed_at, row.notified_at = now, machine.last_seen_at, now, None
        session.add(OpsAlertFailure(key=key, at=now, message=row.message))


def _clear(session: Session, back: list[OpsAlert], now: datetime) -> None:
    steady, soon = [], []
    for row in back:
        needs = _steady_for(session, row.key, now)
        if now - row.last_failed_at >= needs:
            steady.append(row)
        elif needs == STEADY:
            soon.append(row)
    # With those that came back a moment later, in one message.
    if steady and any(now - row.last_failed_at >= STEADY - TOGETHER for row in soon):
        return
    for row in steady:
        row.opened_at = None


@dataclass(frozen=True)
class Post:
    text: str
    cleared: bool
    rows: Sequence[OpsAlert]


def posts(session: Session, settings: Settings, *, now: datetime) -> list[Post]:
    """What to tell admins now: at most one message about machines that are silent, and one about those that are back.
    The caller sets each row's `notified_at` once its message is out."""
    rows = session.scalars(sa.select(OpsAlert).where(_like()).order_by(OpsAlert.key).with_for_update()).all()
    machines = {_key(machine.id): machine for machine in session.scalars(sa.select(PartnerMachine))}
    # Not one that is just back or whose site is closed, and none while nobody can tell.
    silent = [row for row in rows if row.opened_at is not None and row.failures and row.key in machines]
    new = [row for row in silent if row.notified_at is None]
    due = [row for row in silent if row.notified_at is not None and row.notified_at <= now - RENOTIFY]
    cleared = [row for row in rows if row.opened_at is None and row.notified_at is not None and row.key in machines]
    link = f"<{settings.base_url.rstrip('/')}/admin/compute/partner|See the machines>"
    found = []
    if new or due:
        told = silent if due else new
        text = _silent_text(session, [machines[row.key] for row in told], again=not new, now=now)
        others = len(silent) - len(told)
        if others:
            text += f"\n{_count(others, 'other')} {'was' if others == 1 else 'were'} silent already."
        found.append(Post(f"{text}\n{link}", False, told))
    if cleared:
        text = _back_text([(machines[row.key], row) for row in cleared])
        if silent:
            text += f"\n{_count(len(silent), 'other')} {'is' if len(silent) == 1 else 'are'} still silent."
        found.append(Post(text, True, cleared))
    return found


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}"


def _at(when: datetime) -> str:
    return f"{when:%Y-%m-%d %H:%M} UTC"


def _jobs_text(jobs: int, *, machines: int = 1) -> str:
    there = "it" if machines == 1 else "them"
    if not jobs:
        return f"No job was on {there}."
    was, moved = ("was", "it") if jobs == 1 else ("were", "them")
    return f"{_count(jobs, 'job')} {was} on {there}; Krater moves {moved}."


def _silent_text(session: Session, machines: list[PartnerMachine], *, again: bool, now: datetime) -> str:
    from krater.services.ops_alerts import _span

    jobs = jobs_at_last_poll(session, [machine.id for machine in machines])
    still = " (still)" if again else ""
    if len(machines) == 1:
        (machine,) = machines
        return (
            f":rotating_light: *Krater: A partner machine stopped polling*{still}\n"
            f"`{machine.name}` hasn't polled since {_at(machine.last_seen_at)} ({_span(now - machine.last_seen_at)}). "
            f"{_jobs_text(jobs.get(machine.id, 0))} It gets no new jobs until it polls again."
        )
    of_site = dict(
        session.execute(
            sa.select(PartnerMachine.site_code, sa.func.count())
            .where(PartnerMachine.trusted)
            .group_by(PartnerMachine.site_code)
        )
        .tuples()
        .all()
    )
    by_site: dict[str, list[PartnerMachine]] = defaultdict(list)
    for machine in sorted(machines, key=lambda each: each.name):
        by_site[machine.site_code].append(machine)
    lines = [f":rotating_light: *Krater: {len(machines)} partner machines stopped polling*{still}"]
    for code, group in by_site.items():
        names = ", ".join(f"`{machine.machine_key}`" for machine in group[:SHOWN])
        more = f" and {len(group) - SHOWN} more" if len(group) > SHOWN else ""
        since = min(machine.last_seen_at for machine in group)
        on_them = sum(jobs.get(machine.id, 0) for machine in group)
        line = (
            f"• `{code}`: {len(group)} of {_count(of_site[code], 'machine')}, the first since {_at(since)} "
            f"({_span(now - since)}): {names}{more}. {_jobs_text(on_them, machines=len(group))}"
        )
        if len(group) > 1 and len(group) == of_site[code]:
            line += " That is the whole site, so look at its network first."
        lines.append(line)
    lines.append("They get no new jobs until they poll again.")
    return "\n".join(lines)


def _back_text(back: list[tuple[PartnerMachine, OpsAlert]]) -> str:
    from krater.services.ops_alerts import _span

    title = "A partner machine polls again" if len(back) == 1 else f"{len(back)} partner machines poll again"
    lines = [f":white_check_mark: *Krater: {title}*"]
    by_site: dict[str, list[tuple[PartnerMachine, OpsAlert]]] = defaultdict(list)
    for machine, row in sorted(back, key=lambda each: each[0].name):
        by_site[machine.site_code].append((machine, row))
    for code, group in by_site.items():
        names = ", ".join(f"`{machine.machine_key}`" for machine, _ in group[:SHOWN])
        more = f" and {len(group) - SHOWN} more" if len(group) > SHOWN else ""
        what = f"`{group[0][0].name}`" if len(group) == 1 else f"• `{code}`: {names}{more}"
        since = min(row.first_failed_at for _, row in group)
        away = _span(max(row.last_failed_at for _, row in group) - since)
        lines.append(f"{what}, after about {away} (silent since {_at(since)}).")
    return "\n".join(lines)
