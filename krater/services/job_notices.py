"""Which Slack notices about jobs share one message, and what that message says.

A project may run a dozen similar jobs at once, or one job on a dozen machines. A message for each notice of each job
floods the channel, and then nobody reads the one that matters. So a notice that belongs to a message that was already
posted is added to it. Slack tells nobody about an edit, so a person is mentioned once for one matter.

- **Warnings** (an idle GPU, no checkpoint, the cost of data): one message for the jobs of a sweep, or for those of one
  person that are warned about within `TOGETHER`. A matter that the message didn't have yet is also a reply in its
  thread, which mentions the person again.
- **Finished jobs**: the same, without replies.
- **Finished jobs whose files weren't all saved** (`krater.services.saved_files`) never join those: someone has to look.
  They share a message as failed jobs do.
- **Failed and cancelled jobs** share a message only when they ended for the same reason within `TOGETHER` of it, and
  once it is posted only those of the same sweep. Any other failure is a new message in the channel, never a reply or
  an edit: someone has to act on it.
- A job that was submitted after a message was posted, such as one that somebody fixed and ran again, never joins it:
  what became of it is news.
- **A lost machine** of a job on several: the message then says that the job runs again.

The first notice's `AuditEvent` payload keeps where its message is (`KEPT`), and the others which one they joined.
`krater.services.slack_notify.sync_box_notifications` posts. Framework-free.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute.clusters import AUDIT_BACK, AUDIT_LOST
from krater.models import AuditEvent, ComputeJob
from krater.services.compute_jobs import (
    AUDIT_CHECKPOINT_OVERDUE,
    AUDIT_JOB_ENDED,
    AUDIT_JOB_IDLE,
    AUDIT_TRANSFER_WARNING,
)

#: Krater's own key in a notice's payload.
KEPT = "slack"
#: How long a message takes more notices about the same person's jobs, whatever their names.
TOGETHER = timedelta(hours=1)
#: And about the same job, or another one of its sweep. A later one is news again.
SAME_JOBS = timedelta(hours=24)
#: How many jobs a message names for one matter.
NAMED = 10

WARNINGS = (AUDIT_JOB_IDLE, AUDIT_CHECKPOINT_OVERDUE, AUDIT_TRANSFER_WARNING)
MACHINES = (AUDIT_LOST, AUDIT_BACK)
GROUPED = (*WARNINGS, *MACHINES, AUDIT_JOB_ENDED)

#: The number of a sweep's job (`sweeps.expand`), and the machine of one that runs on several.
_NUMBER = re.compile(r"(-\d+)?( \(machine \d+\))?$")
#: Amounts differ between jobs that ended for the same reason.
_MONEY = re.compile(r"\$[\d,.]*\d")


def family(name: str) -> str:
    """What the jobs of one sweep have in common."""
    return _NUMBER.sub("", name)


@dataclass
class Message:
    """One message in a channel: the notices it says, the oldest first, and those of them that are new."""

    events: list[AuditEvent]
    new: list[AuditEvent] = field(default_factory=list)

    @property
    def ts(self) -> str | None:
        return (self.events[0].payload.get(KEPT) or {}).get("ts")

    def posted_at(self, now: datetime) -> datetime:
        at = (self.events[0].payload.get(KEPT) or {}).get("at")
        return datetime.fromisoformat(at) if at else now

    def takes(self, event: AuditEvent, submitted: datetime | None, *, now: datetime) -> bool:
        """Whether `event`, about a job submitted at `submitted`, belongs here."""
        first = self.events[0]
        ours, theirs = first.payload, event.payload
        if _kind(first) != _kind(event) or ours.get("owner_id") != theirs.get("owner_id"):
            return False
        age = now - self.posted_at(now)
        if event.action in MACHINES:
            return ours.get("job_id") == theirs.get("job_id") and age < SAME_JOBS
        if self.ts is not None and submitted is not None and submitted > self.posted_at(now):
            return False
        same = family(theirs.get("job_name", "")) in {family(e.payload.get("job_name", "")) for e in self.events}
        if event.action == AUDIT_JOB_ENDED and (theirs.get("state") != "succeeded" or theirs.get("unsaved")):
            return _reason(first) == _reason(event) and age < TOGETHER and (same or self.ts is None)
        return age < (SAME_JOBS if same else TOGETHER)

    def new_matters(self) -> list[AuditEvent]:
        """The new warnings of a kind that the message didn't have."""
        known = {event.action for event in self.events if event not in self.new}
        return [event for event in self.new if event.action in WARNINGS and event.action not in known]

    def keep(self, ts: str, channel_id: str, *, now: datetime) -> None:
        """Note on its new notices where the message is."""
        first = self.events[0]
        for event in self.new:
            said = (
                {"ts": ts, "channel": channel_id, "at": now.isoformat()}
                if event is first
                else {"joined": str(first.id)}
            )
            event.payload = {**event.payload, KEPT: said}


def _kind(event: AuditEvent) -> str:
    if event.action in WARNINGS:
        return "warnings"
    if event.action in MACHINES:
        return "machines"
    lacks = " unsaved" if event.payload.get("unsaved") else ""
    return f"{event.action} {event.payload.get('state')}{lacks}"


def _reason(event: AuditEvent) -> str:
    return _MONEY.sub("$", event.payload.get("reason") or "")


def posted(session: Session, project_id: uuid.UUID, channel_id: str, *, now: datetime) -> list[Message]:
    """The messages of the project's channel that may take more notices."""
    events = session.scalars(
        sa.select(AuditEvent)
        .where(
            AuditEvent.project_id == project_id,
            AuditEvent.action.in_(GROUPED),
            AuditEvent.payload.has_key(KEPT),
            AuditEvent.created_at > now - 3 * SAME_JOBS,
        )
        .order_by(AuditEvent.created_at, AuditEvent.id)
    ).all()
    found: dict[str, Message] = {}
    for event in events:
        kept = event.payload[KEPT]
        if kept.get("ts") and kept.get("channel") == channel_id:
            found[str(event.id)] = Message([event])
    for event in events:
        if message := found.get(event.payload[KEPT].get("joined") or ""):
            message.events.append(event)
    return list(found.values())


def submitted(session: Session, event: AuditEvent) -> datetime | None:
    """When the job that a notice is about was submitted. None when nobody knows."""
    try:
        job = session.get(ComputeJob, uuid.UUID(event.payload.get("job_id") or ""))
    except ValueError:
        return None
    return job.created_at if job is not None else None


def put(session: Session, event: AuditEvent, messages: list[Message], *, now: datetime) -> None:
    """Add a new notice to the newest message that takes it, or begin one."""
    at = submitted(session, event)
    for message in reversed(messages):
        if message.takes(event, at, now=now):
            break
    else:
        message = Message([])
        messages.append(message)
    if event not in message.events:  # it is there when Slack went away after the edit
        message.events.append(event)
    message.new.append(event)


# -- What a message with several notices says ----------------------------------------------------------------------


def _latest(events: Iterable[AuditEvent]) -> list[AuditEvent]:
    """The last notice about each job."""
    # A job on several machines has a `job_id` for each of them.
    return list({event.payload.get("whole_id") or event.payload.get("job_id"): event for event in events}.values())


def _named(events: Sequence[AuditEvent], name: Callable[[AuditEvent], str]) -> str:
    more = len(events) - NAMED
    return ", ".join(name(event) for event in events[:NAMED]) + (f" and {more} more" if more > 0 else "")


def _machines(event: AuditEvent) -> str:
    idle, machines = event.payload.get("idle_machines"), event.payload.get("machines")
    return f" ({len(idle)} of its {machines} machines)" if idle and len(idle) < machines else ""


def text(
    events: Sequence[AuditEvent],
    *,
    who: str,
    name: Callable[[AuditEvent], str],
    money: Callable[[int], str],
    escape: Callable[[str], str],
) -> list[str] | None:
    """The message's paragraphs, or None when one notice's own words say it all. `name` gives a job's name as a link."""
    first = events[0]
    if first.action not in GROUPED:
        return None
    if first.action in MACHINES:
        losses = sum(event.action == AUDIT_LOST for event in events)
        if losses == 0 or len(events) == 1:
            return None
        last = events[-1]
        often = f" That happened {losses} times by now." if losses > 1 else ""
        if last.action == AUDIT_BACK:
            return [
                f":arrow_forward: *Running again*: {who}, {name(last)} lost a machine and runs again on all "
                f"{last.payload.get('machines')} machines. You don't need to do anything.{often}"
            ]
        return [
            f":warning: *Machine lost*: {who}, {name(last)} lost machine {last.payload.get('number')} of "
            f"{last.payload.get('machines')}. Krater gets another machine and starts it again from the last checkpoint "
            f"that all machines have. You don't need to do anything.{often}"
        ]
    if first.action == AUDIT_JOB_ENDED:
        ended = _latest(events)
        if len(ended) == 1:
            return None
        spent = money(sum(event.payload.get("spend_cents") or 0 for event in ended))
        names = _named(ended, name)
        state = first.payload.get("state")
        lacks = first.payload.get("unsaved")
        if state == "succeeded" and lacks:
            return [
                f":warning: *{len(ended)} jobs finished, but files are missing or may be*: {who}, {names}. Each job's "
                f"page says what Krater has and how to go on. They cost about {spent}."
            ]
        if state == "succeeded":
            return [f":white_check_mark: *{len(ended)} jobs finished*: {who}, {names}. They cost about {spent}."]
        icon, word = (":x:", "failed") if state == "failed" else (":heavy_minus_sign:", "cancelled")
        reason = (ended[-1].payload.get("reason") or "").strip()
        why = f" The reason: {escape(reason)}" if reason else ""
        files = " Files of them are missing or may be: each job's page says what Krater has." if lacks else ""
        return [f"{icon} *{len(ended)} jobs {word}*: {who}, {names}.{why}{files} They cost about {spent}."]

    by_matter = {action: _latest(e for e in events if e.action == action) for action in WARNINGS}
    if sum(map(len, by_matter.values())) == 1:
        return None
    jobs = _latest(events)
    said = [
        f":mag: *Check {len(jobs)} jobs*: {who}, a warning stops no job, so those that still run go on billing."
        if len(jobs) > 1
        else f":mag: *Check your job*: {who}, a warning doesn't stop {name(jobs[0])}: while it runs, it bills."
    ]
    if idle := by_matter[AUDIT_JOB_IDLE]:
        said.append(
            f":hourglass: *GPU idle*, under 5% use for {idle[-1].payload.get('minutes', 0)} minutes: "
            f"{_named(idle, lambda event: name(event) + _machines(event))}. That may be a job that doesn't use the "
            "GPU, or one that is stuck. Check the log, and cancel what isn't doing what you expect."
        )
    if late := by_matter[AUDIT_CHECKPOINT_OVERDUE]:
        said.append(
            f":floppy_disk: *Checkpoints not saving*: {_named(late, name)}. A job that loses its machine starts "
            "again from its last stored checkpoint. It should save to $KRATER_CHECKPOINT_DIR."
        )
    if costly := by_matter[AUDIT_TRANSFER_WARNING]:

        def cost(event: AuditEvent) -> str:
            return f"{name(event)} ({money(event.payload.get('transfer_cents', 0))})"

        said.append(f":warning: *Data transfer cost*, on top of the hourly price: {_named(costly, cost)}.")
    return said
