"""Projects finished before Krater, in the public gallery (docs/SPEC.md "Projects from before Krater").

Admins may add any, and a member an admin invited (`PastProjectInvite`) may add ones they built. It's a draft only
they see until an admin publishes it: a member submits theirs, and an admin publishes it or sends it back with a note.
The people credited are Patchwork members by Patchwork ID, named as Weave does under the gallery's setting for members
under 18, and people without an account by a typed name, which whoever writes it must confirm they agreed to. Every
step is in the audit log."""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import GalleryMinorNames, PastProject, PastProjectInvite
from krater.services import audit, people, private_keys, screenshots
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.projects import SUMMARY_MAX_CHARS, clean_url
from krater.storage.client import ObjectStore
from krater.storage.errors import StorageError
from krater.weave import WeaveClient, WeaveUnavailableError

TITLE_MAX_CHARS = 255
MAX_PEOPLE = 50
#: How many unpublished entries one member may have, so nobody can fill the storage with drafts.
MAX_DRAFTS = 10
NAME_MAX_CHARS = 100


@dataclass(frozen=True)
class Content:
    """What the form holds. `credit_subs` are Patchwork IDs, `credit_names` the names of people without one."""

    title: str = ""
    summary: str = ""
    write_up: str = ""
    demo_url: str | None = None
    repo_url: str | None = None
    tags: tuple[str, ...] = ()
    finished_on: date | None = None
    credit_subs: tuple[str, ...] = ()
    credit_names: tuple[str, ...] = ()
    names_confirmed: bool = False


def content(past: PastProject) -> Content:
    """`past` as the form holds it."""
    return Content(
        title=past.title,
        summary=past.summary,
        write_up=past.write_up,
        demo_url=past.demo_url,
        repo_url=past.repo_url,
        tags=tuple(past.tags),
        finished_on=past.finished_on,
        credit_subs=tuple(past.credit_subs),
        credit_names=tuple(past.credit_names),
        names_confirmed=past.names_confirmed,
    )


def version(past: PastProject) -> str:
    """Changes with what the form holds, and not with the images, which save on their own while it is open."""
    return hashlib.sha256(json.dumps(asdict(content(past)), default=str).encode()).hexdigest()[:16]


def _require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may do this.")


def is_invited(session: Session, actor: Actor) -> bool:
    """Whether `actor` may add and submit entries: admins, and members an admin invited."""
    return actor.is_admin or (
        session.scalar(sa.select(PastProjectInvite.id).where(PastProjectInvite.weave_sub == actor.user.weave_sub))
        is not None
    )


def _require_invited(session: Session, actor: Actor) -> None:
    if not is_invited(session, actor):
        raise NotAllowed("Adding a project from before Krater is by invitation. Ask an admin for one.")


def invites(session: Session, actor: Actor) -> list[PastProjectInvite]:
    """Every standing invitation, newest first."""
    _require_admin(actor)
    return list(session.scalars(sa.select(PastProjectInvite).order_by(PastProjectInvite.created_at.desc())))


def invite(session: Session, actor: Actor, *, sub: str, weave_client: WeaveClient) -> PastProjectInvite:
    """Let the member with Patchwork ID `sub` add projects."""
    _require_admin(actor)
    sub = sub.strip().upper()
    if not sub:
        raise ValidationFailed({"patchwork_id": "Give their Patchwork ID."})
    if session.scalar(sa.select(PastProjectInvite.id).where(PastProjectInvite.weave_sub == sub)) is not None:
        raise ValidationFailed({"patchwork_id": "They already have an invitation."})
    if message := _new_subs_error(weave_client, [sub]):
        raise ValidationFailed({"patchwork_id": message})
    row = PastProjectInvite(weave_sub=sub, invited_by_id=actor.user.id)
    session.add(row)
    session.flush()
    audit.record(session, actor, "past_project_invite", payload={"invited": sub})
    return row


def withdraw_invite(session: Session, actor: Actor, *, invite_id: uuid.UUID) -> None:
    """They can't add or submit any more. What they already added stays."""
    _require_admin(actor)
    row = session.get(PastProjectInvite, invite_id)
    if row is None:
        return
    audit.record(session, actor, "past_project_invite_withdraw", payload={"invited": row.weave_sub})
    session.delete(row)
    session.flush()


def state(past: PastProject) -> str:
    """`draft`, `submitted`, `changes_requested` or `published`."""
    if past.published_at is not None:
        return "published"
    if past.submitted_at is not None:
        return "submitted"
    return "changes_requested" if past.review_note else "draft"


def may_edit(actor: Actor, past: PastProject) -> bool:
    """Admins always; whoever added it only while it's neither waiting for an admin nor public."""
    return actor.is_admin or state(past) in ("draft", "changes_requested")


def _require_editor(actor: Actor, past: PastProject) -> None:
    if past.created_by_id != actor.user.id and not actor.is_admin:
        raise NotAllowed("Only whoever added this project, or an admin, may change it.")
    if not may_edit(actor, past):
        raise InvalidState(
            "It's in the gallery now. Ask an admin to change it."
            if past.published_at is not None
            else "It's waiting for an admin. Take it back to change it."
        )


def list_all(session: Session, actor: Actor) -> list[PastProject]:
    """Every entry, for admins: the ones waiting for them first (longest wait first), then drafts, then published."""
    _require_admin(actor)
    waiting = PastProject.published_at.is_(None) & PastProject.submitted_at.is_not(None)
    return list(
        session.scalars(
            sa.select(PastProject).order_by(
                waiting.desc(),
                PastProject.published_at.is_not(None),
                sa.case((waiting, PastProject.submitted_at)),
                PastProject.created_at.desc(),
            )
        )
    )


def list_own(session: Session, actor: Actor) -> list[PastProject]:
    """The entries `actor` added, newest first."""
    return list(
        session.scalars(
            sa.select(PastProject)
            .where(PastProject.created_by_id == actor.user.id)
            .order_by(PastProject.created_at.desc())
        )
    )


def waiting_count(session: Session) -> int:
    """How many entries wait for an admin."""
    return session.scalar(
        sa.select(sa.func.count())
        .select_from(PastProject)
        .where(PastProject.submitted_at.is_not(None), PastProject.published_at.is_(None))
    )


def published(session: Session) -> list[PastProject]:
    """The entries the public gallery lists. No actor: anyone may see them."""
    return list(session.scalars(sa.select(PastProject).where(PastProject.published_at.is_not(None))))


def find(session: Session, past_id: uuid.UUID) -> PastProject | None:
    """The entry, published or not: the caller checks who may see a draft."""
    return session.get(PastProject, past_id)


def get(session: Session, actor: Actor, past_id: uuid.UUID, *, lock: bool = False) -> PastProject:
    """The entry, for an admin or whoever added it. To anyone else it doesn't exist."""
    past = session.get(PastProject, past_id, with_for_update=lock)
    if past is None or not (actor.is_admin or past.created_by_id == actor.user.id):
        raise NotFound("No such past project.")
    return past


def _record(session: Session, actor: Actor, action: str, past: PastProject, **payload) -> None:
    audit.record(session, actor, action, payload={"past_project_id": str(past.id), "title": past.title, **payload})


def _clean_title(title: str) -> str:
    title = " ".join(title.split())
    if not title:
        raise ValidationFailed({"title": "Give the project a title."})
    if len(title) > TITLE_MAX_CHARS:
        raise ValidationFailed({"title": f"Keep the title to {TITLE_MAX_CHARS} characters."})
    return title


def create(session: Session, actor: Actor, *, title: str) -> PastProject:
    """A new draft with only a title: its images need somewhere to go before the rest is written. A member's own entry
    starts by crediting them; an admin's doesn't, since they usually add someone else's."""
    _require_invited(session, actor)
    private_keys.refuse({"title": title})
    title = _clean_title(title)
    if not actor.is_admin:
        unpublished = sum(1 for past in list_own(session, actor) if past.published_at is None)
        if unpublished >= MAX_DRAFTS:
            raise ValidationFailed({"title": f"You have {MAX_DRAFTS} that aren't published yet. Finish or delete one."})
    past = PastProject(
        title=title, created_by_id=actor.user.id, credit_subs=[] if actor.is_admin else [actor.user.weave_sub]
    )
    session.add(past)
    session.flush()
    _record(session, actor, "past_project_create", past)
    return past


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(cleaned for value in values if (cleaned := " ".join(value.split()))))


def _new_subs_error(weave_client: WeaveClient, subs: Iterable[str]) -> str | None:
    """Why one of `subs` can't be credited. Only those being added are looked up, so someone who has since left
    Patchwork doesn't stop an entry from being edited (the gallery then counts them without a name)."""
    for sub in subs:
        if people.is_email(sub):
            return people.NO_EMAIL_SEARCH
        try:
            if people.find_member(weave_client, sub) is None:
                return f"No Patchwork member has the ID {sub}."
        except WeaveUnavailableError:
            return "Krater couldn't reach Weave to check the Patchwork IDs. Try again in a minute."
    return None


def _missing(new: Content) -> dict[str, str]:
    """What an entry must have to be submitted or published."""
    errors: dict[str, str] = {}
    if not new.summary:
        errors["summary"] = "Say in one sentence what it is: the gallery's list shows it."
    if not new.write_up.strip():
        errors["write_up"] = "Write what they built and how it went."
    if not new.credit_subs and not new.credit_names:
        errors["credit_names"] = "Name at least one person who built it."
    return errors


def save(
    session: Session,
    actor: Actor,
    *,
    past: PastProject,
    new: Content,
    weave_client: WeaveClient,
    expected_version: str | None = None,
    submit: bool = False,
    publish: bool = False,
) -> PastProject:
    """Save the form, and with `submit` send the entry to the admins, or with `publish` (admins) put it in the gallery.
    `ValidationFailed` holds every problem at once. A published entry must stay complete, since a save shows at once.
    `past` should be locked (`get(lock=True)`)."""
    _require_editor(actor, past)
    if publish:
        _require_admin(actor)
    if submit:
        _require_invited(session, actor)
    if expected_version is not None and expected_version != version(past):
        raise InvalidState(
            "Someone else changed this entry while you had it open. Copy your text, then reload the page."
        )

    errors: dict[str, str] = {}

    def checked(clean, *args):
        try:
            return clean(*args)
        except ValidationFailed as exc:
            errors.update(exc.errors)
            return None

    new = Content(
        title=checked(_clean_title, new.title) or "",
        summary=" ".join(new.summary.split()),
        write_up=new.write_up,
        demo_url=checked(clean_url, "demo_url", new.demo_url),
        repo_url=checked(clean_url, "repo_url", new.repo_url),
        tags=_unique(new.tags),
        finished_on=new.finished_on,
        credit_subs=_unique(sub.upper() for sub in new.credit_subs),
        credit_names=_unique(new.credit_names),
        names_confirmed=new.names_confirmed,
    )
    if len(new.summary) > SUMMARY_MAX_CHARS:
        errors["summary"] = f"Keep it to one sentence: {SUMMARY_MAX_CHARS} characters at most."
    if new.finished_on and new.finished_on > datetime.now(UTC).date():
        errors["finished_on"] = "That month hasn't come yet."
    if len(new.credit_subs) + len(new.credit_names) > MAX_PEOPLE:
        errors["credit_names"] = f"Name {MAX_PEOPLE} people at most."
    elif any(len(name) > NAME_MAX_CHARS for name in new.credit_names):
        errors["credit_names"] = f"One name per line, {NAME_MAX_CHARS} characters at most."
    elif any(people.is_email(name) for name in new.credit_names):
        errors["credit_names"] = "Leave out email addresses: the gallery is public."
    if message := _new_subs_error(weave_client, [sub for sub in new.credit_subs if sub not in past.credit_subs]):
        errors["credit_subs"] = message
    if new.credit_names and not new.names_confirmed:
        # For a draft too: Krater holds no name that nobody has vouched for.
        errors["names_confirmed"] = "Confirm that they agreed to be named, or leave the names out for now."
    if submit or publish or past.submitted_at is not None or past.published_at is not None:
        errors = _missing(new) | errors
    errors |= private_keys.errors(
        {
            "title": new.title,
            "summary": new.summary,
            "write_up": new.write_up,
            "tags": new.tags,
            "credit_names": new.credit_names,
        }
    )
    if errors:
        raise ValidationFailed(errors)

    old = content(past)
    changed = [field for field, value in asdict(new).items() if value != getattr(old, field)]
    for field, value in asdict(new).items():
        setattr(past, field, list(value) if isinstance(value, tuple) else value)
    if changed and (past.published_at is not None or past.created_by_id != actor.user.id):
        _record(session, actor, "past_project_edit", past, changed=changed)
    if publish and past.published_at is None:
        past.published_at = datetime.now(UTC)
        past.submitted_at = past.review_note = None
        _record(session, actor, "past_project_publish", past, names_confirmed=past.names_confirmed)
    elif submit and past.published_at is None and past.submitted_at is None:
        past.submitted_at = datetime.now(UTC)
        past.review_note = None
        _record(session, actor, "past_project_submit", past, names_confirmed=past.names_confirmed)
    session.flush()
    return past


def take_back(session: Session, actor: Actor, *, past: PastProject) -> None:
    """Whoever submitted it wants to change it before an admin decides."""
    if past.created_by_id != actor.user.id:
        raise NotAllowed("Only whoever submitted this may take it back.")
    if state(past) != "submitted":
        raise InvalidState("It isn't waiting for an admin any more.")
    past.submitted_at = None
    _record(session, actor, "past_project_take_back", past)
    session.flush()


def send_back(session: Session, actor: Actor, *, past: PastProject, note: str) -> None:
    """An admin asks for changes: it's its owner's to edit and submit again."""
    _require_admin(actor)
    if state(past) != "submitted":
        raise InvalidState("It isn't waiting for an admin any more.")
    if not note.strip():
        raise ValidationFailed({"note": "Say what they should change: they see this."})
    past.submitted_at = None
    past.review_note = note.strip()
    _record(session, actor, "past_project_send_back", past)


def unpublish(session: Session, actor: Actor, *, past: PastProject) -> None:
    """Take the entry out of the gallery; it stays as a draft."""
    _require_admin(actor)
    if past.published_at is None:
        return
    past.published_at = None
    _record(session, actor, "past_project_unpublish", past)


def delete(session: Session, actor: Actor, *, past: PastProject) -> list[str]:
    """Delete the entry for good. Returns its images' keys, for the caller to delete once the deletion is committed."""
    _require_editor(actor, past)
    keys = [*past.screenshot_keys, *past.image_keys]
    _record(session, actor, "past_project_delete", past)
    session.delete(past)
    session.flush()
    return keys


def credited(
    session: Session, weave_client: WeaveClient, past: Content | PastProject, *, minors: GalleryMinorNames
) -> tuple[list[str], int]:
    """How the gallery names who built it: (the names it shows, how many it leaves unnamed)."""
    shown, unnamed = people.public_names_of(weave_client, past.credit_subs, minors=minors)
    return [*shown, *past.credit_names], unnamed


# ── Images: the same three steps and checks as a completion's (`krater.services.screenshots`) ──


def _prefix(past: PastProject) -> str:
    return f"gallery/{past.id}/"


def image_path(past: PastProject, key: str) -> str:
    """Where Krater serves the write-up's image at `key`, for its Markdown to name."""
    return f"/gallery/{past.id}/images/{screenshots.image_name(key)}"


def presign_image(
    actor: Actor, *, past: PastProject, content_type: str, role: str, store: ObjectStore
) -> screenshots.ScreenshotUpload:
    _require_editor(actor, past)
    screenshots.require_role(role)
    if role == screenshots.INLINE and len(past.image_keys) >= screenshots.MAX_INLINE_IMAGES:
        raise screenshots.inline_limit_error()
    return screenshots.issue_upload(store, _prefix(past), content_type)


def confirm_image(
    session: Session, actor: Actor, *, past: PastProject, key: str, role: str, store: ObjectStore
) -> list[str]:
    """Add the uploaded image. Returns the key of a primary image it replaced, for the caller to delete once this is
    committed."""
    _require_editor(actor, past)
    screenshots.require_role(role)
    if not screenshots.issued_under(_prefix(past), key):
        raise NotAllowed("That upload doesn't belong to this entry.")
    if key in past.screenshot_keys or key in past.image_keys:
        return []  # already confirmed; idempotent
    if role == screenshots.INLINE and len(past.image_keys) >= screenshots.MAX_INLINE_IMAGES:
        raise screenshots.inline_limit_error()
    screenshots.check_upload(store, key)

    replaced: list[str] = []
    if role == screenshots.INLINE:
        past.image_keys = [*past.image_keys, key]
    else:
        replaced, past.screenshot_keys = past.screenshot_keys, [key]
    session.flush()
    return replaced


def remove_image(session: Session, actor: Actor, *, past: PastProject, key: str) -> None:
    """Take an image off the entry; the caller deletes it from storage once this is committed."""
    _require_editor(actor, past)

    if key not in past.screenshot_keys and key not in past.image_keys:
        raise InvalidState("That image isn't on this entry.")
    past.screenshot_keys = [existing for existing in past.screenshot_keys if existing != key]
    past.image_keys = [existing for existing in past.image_keys if existing != key]
    session.flush()


def delete_files(store: ObjectStore, keys: Iterable[str]) -> None:
    """Best-effort: a leftover file is harmless, and nothing links to it."""
    for key in keys:
        with contextlib.suppress(StorageError):
            store.delete(key)
