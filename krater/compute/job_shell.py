"""A shell in a running job (docs/compute/shell.md): who may open one, for how long, and the record of each.

Any job can have one, with nothing to ask for when it is queued. It takes the provider's switch (`/admin/compute`, off
by default) and, on a partner's machine, their agreement in the sites file and an agent that passed the escape test with
a shell. An admin can stop shells for one project (`/admin/compute/projects/<id>`). Krater looks at these when the job
starts on a machine (`started`), because the sandbox is made with a shell or without. A job never waits for a machine
that can have one. Then:

- **the member who queued the job** can open it, while they are on the project's team;
- **an admin** can too, in any job, with a reason. The team sees each time, and why;
- nobody else can, also no other member of the team.

One session at a time for a job, on all its machines together. Krater asks Weave when it opens and then every minute
(`check`), and tells the runner at each heartbeat which session may go on (`beat`). A session that isn't named there
ends. So whoever loses access loses the session within a heartbeat, and when Krater can't be sure, it ends too.

The bytes go through a gateway that has no access to Krater's database. Each side brings it a ticket that works once
(`accept`). The connection is ssh from end to end: neither Krater nor the gateway can read it.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeJob,
    ComputeJobKind,
    ComputeProviderSettings,
    ComputeShellSession,
    Project,
    ProjectComputeSettings,
    User,
)
from krater.models.compute_job import ACTIVE_JOB_STATES, ComputeJobState
from krater.services import audit, private_keys, ssh_keys, teams
from krater.services import users as user_service
from krater.services.actor import Actor
from krater.services.errors import DomainError, InvalidState, NotAllowed, ValidationFailed
from krater.weave import WeaveClient, WeaveUnavailableError

#: The defaults of the limits that admins set for each provider (`limits`, `provider_settings.SHELL_LIMITS`).
MINUTES, IDLE_MINUTES, MAX_MB = 60, 10, 1024

TICKET_LIFE = timedelta(minutes=2)
#: Both sides are at the gateway by then, or nothing comes of it.
JOIN_LIMIT = timedelta(minutes=3)
#: The runner's last word on whether a shell can open is this fresh. It comes once a minute, and one may get lost.
FRESH = timedelta(seconds=150)
#: Without an answer from Weave for this long, a session ends.
CHECK_LIMIT = timedelta(minutes=10)
#: The runner ends a session on time by itself, and then says how it went.
REPORT_GRACE = timedelta(minutes=2)
MAX_KEYS = 50

MAX_REASON = 500
AUDIT_OPENED = "compute_shell_opened"
AUDIT_REFUSED = "compute_shell_refused"
AUDIT_ENDED = "compute_shell_ended"
AUDIT_ALLOWED = "compute_shells_allowed"
AUDIT_STOPPED = "compute_shells_stopped"

#: Why a session ended, in words. The first ones are the runner's (`runner/shell.go`).
REASONS = {
    "logout": "logged out",
    "idle": "nothing typed for too long",
    "time": "its time was up",
    "bytes": "it moved as much data as it may",
    "revoked": "Krater ended it",
    "no_contact": "the machine couldn't reach Krater",
    "job_ended": "the job ended or moved",
    "lost": "the connection broke",
    "failed": "it didn't connect",
    "replaced": "opened again by the same person",
    "stopped": "ended on the job's page",
}
RUNNER_REASONS = frozenset(list(REASONS)[:9])
_HOST_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{60,100}={0,2}")
NO_REASON = "Say why you open a shell in this team's job. The team sees it."


@dataclass(frozen=True)
class Limits:
    minutes: int = MINUTES
    idle_minutes: int = IDLE_MINUTES
    max_mb: int = MAX_MB


def limits(session: Session, provider: str) -> Limits:
    row = session.get(ComputeProviderSettings, provider)
    if row is None:
        return Limits()
    return Limits(
        minutes=row.shell_minutes or MINUTES,
        idle_minutes=row.shell_idle_minutes or IDLE_MINUTES,
        max_mb=row.shell_max_mb or MAX_MB,
    )


# -- The switches -------------------------------------------------------------------------------------------------


def on_for(session: Session, provider: str) -> bool:
    info = providers.info(provider)
    if info is None or not info.shells:
        return False
    found = sa.select(ComputeProviderSettings.shells).where(ComputeProviderSettings.provider == provider)
    return bool(session.scalar(found))


def allowed(session: Session, project_id: uuid.UUID) -> bool:
    """Whether the project's jobs may have a shell, read afresh: yes, unless an admin stopped it."""
    found = sa.select(ProjectComputeSettings.shells).where(ProjectComputeSettings.project_id == project_id)
    return session.scalar(found) is not False


def why_off(session: Session, project_id: uuid.UUID, provider: str) -> str | None:
    """Why a job of the project can't have a shell on `provider` now. None if it can."""
    if not on_for(session, provider):
        return "Shells are off there."
    if not allowed(session, project_id):
        return "An admin stopped shells for this project."
    return None


def allow(session: Session, actor: Actor, project: Project, allow: bool, *, reason: str) -> None:
    """Stop shells for `project` or allow them again, by an admin with a reason. An admin on the team can only stop
    them. Once stopped, open sessions end."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can allow shells.")
    if allow and teams.has_conflict(project, actor.user.id):
        raise NotAllowed("An admin who isn't on the project's team allows its shells.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationFailed({"shell_reason": "A reason is required."})
    private_keys.refuse({"shell_reason": reason})
    session.execute(sa.select(Project.id).where(Project.id == project.id).with_for_update())
    if allowed(session, project.id) == allow:
        return
    row = session.get(ProjectComputeSettings, project.id, populate_existing=True)
    if row is None:
        row = ProjectComputeSettings(project_id=project.id)
        session.add(row)
    row.shells, row.updated_by_id = allow, actor.user.id
    audit.record(session, actor, AUDIT_ALLOWED if allow else AUDIT_STOPPED, project=project, reason=reason)


# -- Opening one --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Opened:
    row: ComputeShellSession
    #: The person's, for the gateway. Nothing keeps it.
    ticket: str
    host_key: str


def _hash(ticket: str) -> str:
    return hashlib.sha256(ticket.encode()).hexdigest()


def run_id(job: ComputeJob) -> uuid.UUID:
    return job.cluster_id or job.id


def _is_theirs(actor: Actor, job: ComputeJob) -> bool:
    if job.project.admin_test and not actor.is_admin:
        return False
    return job.submitter_id == actor.user.id and teams.on_team(job.project, actor.user.id)


def may_open(actor: Actor, job: ComputeJob) -> bool:
    return actor.is_admin or _is_theirs(actor, job)


def _said(instance: ComputeInstance) -> dict[str, Any]:
    said = (instance.last_heartbeat or {}).get("shell")
    return said if isinstance(said, dict) else {}


def _agreed(session: Session, instance: ComputeInstance) -> bool:
    if instance.provider != "partner":
        return True
    from krater.partner.shells import agreed

    return agreed(session, instance)


def _proven(session: Session, instance: ComputeInstance) -> bool | None:
    if instance.provider != "partner":
        return True
    from krater.partner.shells import proven

    return proven(session, instance)


def _where(job: ComputeJob) -> str:
    return f" on machine {job.cluster_number}" if job.cluster_id is not None else ""


def _live(job: ComputeJob) -> ComputeInstance | None:
    live = [row for row in job.instances if row.is_live and row.destroy_requested_at is None]
    return live[-1] if live else None


def machine(job: ComputeJob, number: int | None) -> ComputeJob:
    """The machine of `job`'s that the shell opens on: `number`, or the first."""
    if job.cluster is None:
        if number not in (None, 1):
            raise ValidationFailed({"machine": "The job runs on one machine."})
        return job
    for row in job.cluster.members:
        if row.cluster_number == (number or 1):
            return row
    raise ValidationFailed({"machine": f"The job's machines are numbered from 1 to {job.cluster.machines}."})


def possible(job: ComputeJob) -> bool:
    """Whether jobs like this one ever have a shell."""
    info = providers.info(job.provider)
    return job.kind is ComputeJobKind.JOB and info is not None and info.shells


def why_not_now(session: Session, job: ComputeJob, *, now: datetime) -> str | None:
    """Why no shell can open on this machine of the job now, whoever asks. None if one can."""
    if not possible(job):
        return "Jobs have no shell there."
    instance = _live(job)
    if job.state is not ComputeJobState.RUNNING or instance is None:
        return f"The job isn't running{_where(job)}."
    # Before the switches: whatever they say, no shell opens there.
    if (proven := _proven(session, instance)) is None:
        return f"The machine's agent, Krater's program there, is too old for a shell{_where(job)}."
    if (off := why_off(session, job.project_id, job.provider)) is not None:
        return off
    if not _agreed(session, instance):
        return "Jobs have no shell on this machine."
    if not instance.shell_offered:
        if not proven:
            return f"The machine hasn't passed its safety test for shells{_where(job)}, so this job has none."
        return f"The job started before it could have a shell{_where(job)}. A job that starts now can."
    said, at = _said(instance), instance.last_heartbeat_at
    if not (said.get("ready") and said.get("host_key")) or at is None or at < now - FRESH:
        return f"The shell isn't ready{_where(job)}. Try again in a minute, or look in the job's log for the reason."
    return None


def open_session(session: Session, job: ComputeJob) -> ComputeShellSession | None:
    return session.scalar(
        sa.select(ComputeShellSession).where(
            ComputeShellSession.run_id == run_id(job), ComputeShellSession.ended_at.is_(None)
        )
    )


def history(session: Session, job: ComputeJob, *, most: int = 20) -> list[ComputeShellSession]:
    """The job's sessions for its team, newest first."""
    return list(
        session.scalars(
            sa.select(ComputeShellSession)
            .where(ComputeShellSession.run_id == run_id(job))
            .order_by(ComputeShellSession.created_at.desc())
            .limit(most)
        )
    )


def open_shell(
    session: Session, actor: Actor, job: ComputeJob, *, number: int | None = None, reason: str = "", now: datetime
) -> Opened:
    """Start a session for `actor`, whose access Weave has just confirmed. The same person's open session of this job
    ends first: their connection may be gone without a word."""
    if not may_open(actor, job):
        raise NotAllowed("Only the member who queued this job, or an admin, can open a shell in it.")
    job = machine(job, number)
    as_admin = not _is_theirs(actor, job)
    reason = (reason or "").strip()
    if as_admin and not reason:
        raise ValidationFailed({"reason": NO_REASON})
    if len(reason) > MAX_REASON:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_REASON} characters."})
    private_keys.refuse({"reason": reason})
    if (why := why_not_now(session, job, now=now)) is not None:
        raise InvalidState(why)
    keys = ssh_keys.list_keys(session, actor.user)[:MAX_KEYS]
    if not keys:
        raise InvalidState("Add your SSH public key to your account first. The shell takes no other key.")
    # Two at once: the second waits here, and then sees the first.
    session.execute(sa.select(sa.func.pg_advisory_xact_lock(run_id(job).int & (2**63 - 1))))
    if (before := open_session(session, job)) is not None:
        if before.user_id != actor.user.id:
            raise InvalidState("Someone else has a shell open in this job. A job has one at a time.")
        _end(session, before, "replaced", now=now, actor=actor)
    instance, most, ticket = _live(job), limits(session, job.provider), secrets.token_urlsafe(32)
    row = ComputeShellSession(
        run_id=run_id(job),
        job_id=job.id,
        instance_id=instance.id,
        user_id=actor.user.id,
        as_admin=as_admin,
        reason=reason or None,
        key_fingerprints=[key.fingerprint for key in keys],
        created_at=now,
        ends_at=now + timedelta(minutes=most.minutes),
        idle_seconds=most.idle_minutes * 60,
        max_bytes=most.max_mb * 1024 * 1024,
        checked_at=now,
        member_ticket_hash=_hash(ticket),
        member_ticket_expires_at=now + TICKET_LIFE,
    )
    session.add(row)
    session.flush()
    who = "An admin" if as_admin else "The member who queued the job"
    why = f" The reason: {reason}" if as_admin else ""
    _event(session, row, "shell_opened", f"{who} opened a shell{_where(job)}.{why}", now=now)
    audit.record(
        session,
        actor,
        AUDIT_OPENED,
        project=job.project,
        payload={**_facts(row), "as_admin": as_admin, "keys": row.key_fingerprints},
        reason=reason or None,
    )
    return Opened(row=row, ticket=ticket, host_key=_said(instance)["host_key"])


def refused(session: Session, actor: Actor, job: ComputeJob) -> None:
    """Keep that someone tried who may not. For a transaction of its own, since the attempt's was undone."""
    audit.record(session, actor, AUDIT_REFUSED, project=job.project, payload={"job_id": str(job.id)})


def _facts(row: ComputeShellSession) -> dict[str, Any]:
    return {"session_id": str(row.id), "job_id": str(row.job_id), "instance_id": str(row.instance_id)}


def _event(session: Session, row: ComputeShellSession, kind: str, message: str, *, now: datetime) -> None:
    event = ComputeEvent(job_id=row.job_id, instance_id=row.instance_id, kind=kind, message=message, at=now)
    event.payload = {"session_id": str(row.id), "by": str(row.user_id)}
    session.add(event)


# -- Ending one ---------------------------------------------------------------------------------------------------


def _end(
    session: Session, row: ComputeShellSession, reason: str, *, now: datetime, actor: Actor | None = None, why: str = ""
) -> None:
    row.ended_at, row.end_reason, row.ended_by_id = now, reason, actor.user.id if actor is not None else None
    row.member_ticket_hash = row.runner_ticket_hash = None
    minutes = max(round((now - row.created_at).total_seconds() / 60), 1)
    whose = "admin's shell" if row.as_admin else "shell"
    message = f"The {whose}{_where(row.job)} ended after about {minutes} min: {REASONS[reason]}."
    if why:
        message += f" The reason: {why}"
    _event(session, row, "shell_ended", message, now=now)
    payload = {**_facts(row), "end": reason, "user_id": str(row.user_id)}
    audit.record(session, actor, AUDIT_ENDED, project=row.job.project, payload=payload, reason=why or None)
    session.flush()


def end_shell(session: Session, actor: Actor, job: ComputeJob, *, now: datetime, reason: str = "") -> None:
    """End the job's open session, by the project's team or an admin: whoever could cancel the job. An admin says why,
    unless it is their own."""
    if not (actor.is_admin or teams.on_team(job.project, actor.user.id)):
        raise NotAllowed("Only the project's team or an admin can end this shell.")
    row = open_session(session, job)
    if row is None:
        return
    reason = (reason or "").strip()
    if row.user_id == actor.user.id or teams.on_team(job.project, actor.user.id):
        reason = ""
    elif not reason or len(reason) > MAX_REASON:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_REASON} characters: the team reads it."})
    private_keys.refuse({"reason": reason})
    if _lock(session, row):
        _end(session, row, "stopped", now=now, actor=actor, why=reason)


def _lock(session: Session, row: ComputeShellSession) -> bool:
    """Lock it and read it again. False if it has ended meanwhile."""
    session.refresh(row, with_for_update=True)
    return row.ended_at is None


def _why_over(session: Session, row: ComputeShellSession, *, now: datetime) -> str | None:
    """Why an open session may not go on, as far as Krater itself knows."""
    job, instance = row.job, row.instance
    if job.state not in ACTIVE_JOB_STATES or not instance.is_live or instance.destroy_requested_at is not None:
        return "job_ended"
    if now >= row.ends_at:
        return "time"
    if not (row.member_joined_at and row.runner_joined_at) and now >= row.created_at + JOIN_LIMIT:
        return "failed"
    if (
        why_off(session, job.project_id, job.provider) is not None
        or not _agreed(session, instance)
        or now >= row.checked_at + CHECK_LIMIT
        or not (row.as_admin or (job.submitter_id == row.user_id and teams.on_team(job.project, row.user_id)))
        or not _keys(session, row)
    ):
        return "revoked"
    return None


def _keys(session: Session, row: ComputeShellSession) -> list[str]:
    """Of the keys it was opened with, those that are still on the account."""
    user = session.get(User, row.user_id)
    return [k.authorized_keys_line for k in ssh_keys.list_keys(session, user) if k.fingerprint in row.key_fingerprints]


def check(session: Session, weave_client: WeaveClient, *, now: datetime) -> int:
    """The worker's look at every open session, each minute: ends those that may not go on or whose machine is silent,
    and asks Weave again about the person. Commits each. Returns how many it ended."""
    ended = 0
    ids = list(session.scalars(sa.select(ComputeShellSession.id).where(ComputeShellSession.ended_at.is_(None))))
    for key in ids:
        row = session.get(ComputeShellSession, key)
        over = _why_over(session, row, now=now)
        if over == "time" and now < row.ends_at + REPORT_GRACE:
            over = None  # its runner says so in a moment, and how many bytes
        elif over is None:
            try:
                actor = user_service.authorize(session, weave_client, row.user)
                if not (actor.is_admin if row.as_admin else _is_theirs(actor, row.job)):
                    over = "revoked"
            except WeaveUnavailableError:
                session.rollback()
                continue
            except DomainError:  # no longer a member
                over = "revoked"
        if _lock(session, row):
            if over is not None:
                _end(session, row, over, now=now)
                ended += 1
            elif now < row.ends_at:
                row.checked_at = now
        session.commit()
    return ended


# -- The runner ---------------------------------------------------------------------------------------------------


def started(session: Session, instance: ComputeInstance, *, now: datetime) -> bool:
    """A runner starts (again), so it has no session. Returns whether it makes a shell ready. Any doubt means that it
    doesn't: then it runs the job as it did before there were shells."""
    _end_all(session, ComputeShellSession.instance_id == instance.id, now=now)
    job = instance.job
    instance.shell_offered = (
        possible(job)
        and why_off(session, job.project_id, job.provider) is None
        and _proven(session, instance) is True
        and _agreed(session, instance)
    )
    return instance.shell_offered


def job_over(session: Session, job: ComputeJob, *, now: datetime) -> None:
    _end_all(session, ComputeShellSession.job_id == job.id, now=now)


def _end_all(session: Session, which: sa.ColumnElement[bool], *, now: datetime) -> None:
    stmt = sa.select(ComputeShellSession).where(which, ComputeShellSession.ended_at.is_(None)).with_for_update()
    for row in session.scalars(stmt):
        _end(session, row, "job_ended", now=now)


def said(value: object) -> dict[str, Any]:
    """What a heartbeat says about the shell, checked: whether one can open, and the host key."""
    if not isinstance(value, dict):
        return {}
    key = value.get("host_key")
    fine = isinstance(key, str) and _HOST_KEY.fullmatch(key) is not None
    return {"ready": value.get("ready") is True and fine, "host_key": key if fine else None}


def beat(session: Session, instance: ComputeInstance, *, now: datetime) -> dict[str, Any]:
    """The answer to a heartbeat: the session that may be open on this machine now, or none."""
    row = session.scalar(
        sa.select(ComputeShellSession)
        .where(ComputeShellSession.instance_id == instance.id, ComputeShellSession.ended_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return {"session": None}
    if (over := _why_over(session, row, now=now)) is not None:
        _end(session, row, over, now=now)
        return {"session": None}
    ticket = ""
    if row.runner_joined_at is None:  # a new one each time: the last answer may not have arrived
        ticket = secrets.token_urlsafe(32)
        row.runner_ticket_hash, row.runner_ticket_expires_at = _hash(ticket), now + TICKET_LIFE
        session.flush()
    return {
        "session": {
            "id": str(row.id),
            "ticket": ticket,
            "keys": _keys(session, row),
            "ends_in": max(int((row.ends_at - now).total_seconds()), 1),
            "idle_seconds": row.idle_seconds,
            "max_bytes": row.max_bytes,
        }
    }


def ended(session: Session, instance: ComputeInstance, body: dict[str, Any], *, now: datetime) -> None:
    """The runner says that a session of its own machine ended, and how."""
    try:
        key = uuid.UUID(str(body.get("session")))
    except ValueError:
        raise ValidationFailed({"session": "Give the session's id."}) from None
    row = session.scalar(
        sa.select(ComputeShellSession)
        .where(ComputeShellSession.id == key, ComputeShellSession.instance_id == instance.id)
        .with_for_update()
    )
    if row is None:
        raise NotAllowed("This machine has no such session.")
    for name in ("bytes_in", "bytes_out"):
        value = body.get(name)
        if type(value) is int and 0 <= value < 2**62 and getattr(row, name) is None:
            setattr(row, name, value)
    if row.ended_at is None:
        reason = body.get("reason")
        _end(session, row, reason if reason in RUNNER_REASONS else "lost", now=now)
    session.flush()


# -- The gateway --------------------------------------------------------------------------------------------------

SIDES = ("member", "runner")


def accept(session: Session, ticket: str, side: str, *, now: datetime) -> dict[str, Any]:
    """Use up a ticket. The gateway joins the two sides that name the same session."""
    if side not in SIDES or not ticket or len(ticket) > 200:
        raise NotAllowed("No such ticket.")
    column = getattr(ComputeShellSession, f"{side}_ticket_hash")
    row = session.scalar(sa.select(ComputeShellSession).where(column == _hash(ticket)).with_for_update())
    if row is None or row.ended_at is not None or getattr(row, f"{side}_ticket_expires_at") <= now:
        raise NotAllowed("No such ticket.")
    if _why_over(session, row, now=now) is not None:
        raise NotAllowed("This session is over.")
    setattr(row, f"{side}_ticket_hash", None)
    setattr(row, f"{side}_joined_at", now)
    session.flush()
    return {"session": str(row.id), "ends_in": max(int((row.ends_at - now).total_seconds()), 1)}
