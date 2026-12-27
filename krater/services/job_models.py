"""The model that a job names: "Qwen/Qwen3-8B" on Hugging Face, or a folder of the project's inputs. Krater puts its
weights on the job's machines, in `$KRATER_MODEL_DIR`, before the command (docs/compute/models.md).

`choose` turns what the team typed into a `StoredModel` when the job is queued, so that a wrong name, a licence or a
model that is too big is said at once and not on a machine. `krater.compute.model_fetch` then fetches it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater import hub as hub_module
from krater.compute import job_refs, model_fetch, model_layout, runner_api
from krater.compute.model_layout import Unusable
from krater.config import get_settings
from krater.hub import HubError, HubModel, NeedsLicense, NoSuchModel
from krater.models import ComputeCluster, ComputeInstance, ComputeJob, ComputeJobKind, Project, StoredModel
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.stored_model import MODEL_FAILED, MODEL_PENDING, MODEL_READY, MODEL_REMOVED
from krater.partner.model_sharing import machines_with
from krater.services.errors import ValidationFailed
from krater.storage import ObjectStore, StorageError

if TYPE_CHECKING:
    from krater.services.compute_jobs import JobSpec

GB = 1_000_000_000
#: What a machine's disk needs beside the model: the image's own room is asked for apart.
SPARE_DISK_GB = 10
_ON_HUB = re.compile(
    r"(?P<repo>[A-Za-z0-9][\w.-]{0,95}/[A-Za-z0-9][\w.-]{0,95})(?:@(?P<revision>[\w./-]{1,100}))?(?::(?P<file>[^:]{1,300}))?"
)
_ADDRESS = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:huggingface\.co|hf\.co)/(?P<repo>[^/?#]+/[^/?#]+)"
    r"(?:/(?:tree|blob|resolve)/(?P<revision>[^/?#]+)(?:/(?P<file>[^?#]+))?)?/?(?:[?#].*)?$"
)
#: How long what Hugging Face said about a model counts: the form asks for a price and then queues the job.
_ASKED_SECONDS = 300
_asked: dict[tuple[str, str], tuple[float, HubModel]] = {}
#: The manifest of a folder that no job used for this long goes.
FOLDER_KEPT = timedelta(days=30)


def _refuse(why: str) -> ValidationFailed:
    return ValidationFailed({"model": why})


def clean(text: str) -> str:
    """What was typed, as Krater writes it: a web address of Hugging Face becomes `owner/name`."""
    text = text.strip()
    if found := _ADDRESS.match(text):
        name = found["repo"]
        if found["revision"] and found["revision"] != "main":
            name += f"@{found['revision']}"
        file = found["file"]
        return f"{name}:{file}" if file and "." in file else name
    return text


def choose(session: Session, project: Project, spec: JobSpec, store: ObjectStore | None, *, now: datetime) -> JobSpec:
    """`spec` with its model found, and with a disk that holds it. Raises `ValidationFailed`."""
    if not (spec.model or "").strip():
        return replace(spec, model=None, split_model=False)
    if spec.kind is ComputeJobKind.BOX:
        raise _refuse("Krater brings models to jobs, not boxes. In a box, download it into /workspace.")
    if store is None:
        raise _refuse("Krater's storage isn't set up, so a job can't name a model.")
    if job_refs.is_ref(spec.model.strip()):
        raise _refuse(
            "Another job's files can't be the model. Name them as an input, and have your command load them from "
            "$KRATER_INPUT_DIR."
        )
    name = clean(spec.model)
    if len(name) > 300:
        raise _refuse("That's too long for a model's name.")
    try:
        model = _own(session, project, name, store, now) or _on_hub(session, name, store, now)
    except Unusable as exc:
        raise _refuse(f"Krater can't use {name}: {exc}") from None
    except StorageError:
        raise _refuse("Krater's storage didn't answer. Try again in a minute.") from None
    machines = max(1, spec.machines)
    split = spec.split_model and machines > 1
    share = most_bytes(model, machines if split else 1, store)
    disk = spec.disk_gb
    if disk * GB < share + SPARE_DISK_GB * GB:
        disk = math.ceil(share / GB) + max(SPARE_DISK_GB, disk)
    return replace(spec, model=name, split_model=split, model_id=model.id, model_bytes=share, disk_gb=disk)


def most_bytes(model: StoredModel, machines: int, store: ObjectStore | None = None) -> int:
    """The most that one of `machines` stores of a model that is split over them."""
    if machines <= 1:
        return model.total_bytes
    if model.layers is None and model.state == MODEL_READY:
        return model.total_bytes  # it can't be split
    if model.ready and store is not None and (text := _manifest(store, model)) is not None:
        if model.layers < machines:
            return model.total_bytes
        return max(model_layout.bytes_for(text, number=n, machines=machines) for n in (1, machines, machines // 2 + 1))
    # Not fetched yet, so its layers aren't known: an even share, and half as much for what isn't in a layer.
    return min(model.total_bytes, math.ceil(model.total_bytes / machines * 1.5))


def _manifest(store: ObjectStore, model: StoredModel) -> dict[str, Any] | None:
    text = b"".join(store.iter_bytes(model.manifest_key)) if store.head(model.manifest_key) is not None else None
    return json.loads(text) if text else None


def from_hub(session: Session, name: str, store: ObjectStore, *, now: datetime) -> StoredModel:
    """The model `name` (`clean`ed) on Hugging Face, for a team that wants it before a job (`model_requests`)."""
    if len(name) > 300:
        raise _refuse("That's too long for a model's name.")
    try:
        return _on_hub(session, name, store, now)
    except Unusable as exc:
        raise _refuse(f"Krater can't use {name}: {exc}") from None


# -- A folder of the project's inputs -----------------------------------------------------------------------


def _own(session: Session, project: Project, name: str, store: ObjectStore, now: datetime) -> StoredModel | None:
    try:
        folder = runner_api.check_name(name.removesuffix("/")) + "/"
    except ValidationFailed:
        return None
    prefix = runner_api.inputs_prefix(project.id) + folder
    items = {item.key[len(prefix) :]: item for item in store.list_prefix(prefix)}
    if not items:
        if name.endswith("/") or "/" not in name:
            raise _refuse(
                f"{name} is no folder of the project's inputs. For a model on Hugging Face give its owner too, such as "
                "Qwen/Qwen3-8B. For your own, upload the folder to the project's inputs first."
            )
        return None
    names = model_layout.wanted((each, item.size_bytes) for each, item in items.items())
    print_ = hashlib.sha256(
        json.dumps([(n, items[n].size_bytes, str(items[n].last_modified)) for n in names]).encode()
    ).hexdigest()
    source = f"inputs:{project.id}:{folder}:{print_}"
    model = session.scalars(sa.select(StoredModel).where(StoredModel.source == source)).one_or_none()
    if model is not None and model.ready:
        model.used_at = now
        return model
    done = {}
    for each in names:
        size, key = items[each].size_bytes, prefix + each
        pieces = [model_layout.Piece(each, each, 0, size)]
        if each.endswith(".safetensors"):
            length = model_layout.header_length(store.read_range(key, 0, 8) or b"")
            header = store.read_range(key, 8, length) or b""
            pieces = model_layout.cut(each, header, size)
        done[each] = [model_layout.as_done(piece, sha256=None, source=source) for piece in pieces]
    files = [{"name": each, "size": items[each].size_bytes, "sha256": None} for each in names]
    manifest, layers = model_layout.manifest(files, done, source=source)
    if model is None:
        values = dict(id=uuid.uuid4(), source=source, name=folder, created_at=now, used_at=now, files=files)
        # Another job may name the same new folder in the same moment: this waits for it, and takes its row.
        new = insert(StoredModel).values(**values, total_bytes=0, state=MODEL_PENDING)
        session.execute(new.on_conflict_do_nothing(index_elements=["source"]))
        model = session.scalars(sa.select(StoredModel).where(StoredModel.source == source).with_for_update()).one()
        if model.ready:
            model.used_at = now
            return model
    model.name, model.project_id, model.done, model.layers = folder, project.id, {}, layers
    model.total_bytes, model.state, model.finished_at = sum(f["size"] for f in files), MODEL_READY, now
    store.put_bytes(model.manifest_key, json.dumps(manifest).encode(), content_type="application/json")
    session.flush()
    return model


# -- Hugging Face -------------------------------------------------------------------------------------------


def _ask(repo: str, revision: str) -> HubModel:
    key = (repo, revision)
    if (known := _asked.get(key)) and time.monotonic() - known[0] < _ASKED_SECONDS:
        return known[1]
    found = hub_module.get_hub().describe(repo, revision)
    if len(_asked) > 500:
        _asked.clear()
    _asked[key] = (time.monotonic(), found)
    return found


def _on_hub(session: Session, name: str, store: ObjectStore, now: datetime) -> StoredModel:
    match = _ON_HUB.fullmatch(name)
    if match is None:
        raise _refuse("Give a model on Hugging Face as owner/name, such as Qwen/Qwen3-8B, or a folder of the inputs.")
    settings = get_settings()
    limit = model_fetch.limit_bytes(settings)
    if limit <= 0:
        raise _refuse("This Krater fetches no models. Upload it to the project's inputs and name its folder here.")
    repo, only = match["repo"], match["file"]
    try:
        found = _ask(repo, match["revision"] or "main")
    except NoSuchModel:
        version = f" with the version {match['revision']}" if match["revision"] else ""
        raise _refuse(
            f"Hugging Face has no public model {repo}{version}. Its name is owner/name, as in its web address."
        ) from None
    except NeedsLicense:
        raise _refuse(
            f"{repo} asks people to accept its licence on Hugging Face first, which Krater can't do for you. Accept it "
            "there, download the model, upload the folder to the project's inputs, and name the folder here."
        ) from None
    except HubError:
        raise _refuse("Hugging Face didn't answer Krater. Try again in a minute.") from None
    names = set(model_layout.wanted(((f.name, f.size) for f in found.files), only))
    files = [{"name": f.name, "size": f.size, "sha256": f.sha256} for f in found.files if f.name in names]
    total = sum(f["size"] for f in files)
    if total > limit:
        raise _refuse(
            f"{repo} has {total / GB:.0f} GB, and Krater stores models of up to {limit / GB:.0f} GB. Take a smaller or "
            "a quantized one, or have the job download it itself."
        )
    if only:
        only = ",".join(model_layout.named_files(names, only))
    source = f"hf:{found.repo}@{found.revision}" + (f":{only}" if only else "")
    values = dict(
        id=uuid.uuid4(),
        source=source,
        name=found.repo + (f":{only}" if only else ""),
        repo=found.repo,
        revision=found.revision,
        license=found.license,
        files=files,
        total_bytes=total,
        state=MODEL_PENDING,
        created_at=now,
        used_at=now,
    )
    session.execute(insert(StoredModel).values(**values).on_conflict_do_nothing(index_elements=["source"]))
    model = session.scalars(sa.select(StoredModel).where(StoredModel.source == source).with_for_update()).one()
    model.used_at = now
    if model.state in (MODEL_FAILED, MODEL_REMOVED):
        model.state, model.attempts, model.next_try_at, model.error = MODEL_PENDING, 0, None, None
    session.flush()
    return model


# -- While a job waits, and on its machine --------------------------------------------------------------------


def waiting(model: StoredModel) -> str:
    """Why a job doesn't start yet, for its team."""
    size = f"{model.fetched_bytes / GB:.1f} of {model.total_bytes / GB:.1f} GB"
    text = f"Waiting: Krater fetches the model {model.name} from Hugging Face, {size}."
    if model.error:
        return f"{text} {model.error} It tries again soon."
    if model.progress_at is None:
        return f"{text} Not begun yet: Krater checks its storage first, and fetches one model at a time."
    return text


def failed(model: StoredModel) -> str:
    return f"Krater couldn't fetch the model {model.name}. {model.error or ''}".strip()


def start(job: ComputeJob, *, now: datetime) -> dict[str, Any] | None:
    """What the runner learns when it starts: how the model is split, if it is."""
    model = job.model
    if model is None:
        return None
    model.used_at = now
    said: dict[str, Any] = {"name": job.model_name or model.name, "partition": None, "note": None}
    machines = job.cluster.machines if job.cluster is not None else 1
    if job.model_split and machines > 1:
        if model.layers is not None and model.layers >= machines:
            said["partition"] = model_layout.partition(model.layers, machines)
        else:
            said["note"] = "Krater can't split this model by layers, so each machine gets all of it."
    return said


#: As long as a partner's machine keeps a project's files by default (`shared_keep_days`).
KEPT_ON_MACHINES = timedelta(days=14)
#: The runner keeps larger inputs only (`largeInput` in runner/weights.go).
KEPT_INPUT_BYTES = 64 * 1024**2


def machines_that_kept(session: Session, job: ComputeJob, *, now: datetime) -> set[str]:
    """The machines (by the provider's id) that probably still have `job`'s model or large inputs, because a job of its
    project had them there, or because they say so. Wrong is no harm: the runner looks what is there."""
    same = []
    if job.model_id is not None:
        same.append(ComputeJob.model_id == job.model_id)
    if job.input_names and job.named_inputs_bytes >= KEPT_INPUT_BYTES:
        same.append(ComputeJob.input_names == job.input_names)
    if not same:
        return set()
    found = session.scalars(
        sa.select(ComputeInstance.provider_machine_id)
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(
            ComputeJob.project_id == job.project_id,
            ComputeInstance.provider == job.provider,
            ComputeInstance.provider_machine_id.is_not(None),
            ComputeInstance.runner_started_at >= now - KEPT_ON_MACHINES,
            sa.or_(*same),
        )
        .distinct()
    )
    kept, say = set(found), set()
    if job.provider == "partner" and job.model is not None and job.model.repo is not None and not job.model_split:
        # Any project's job can use a public model that is there, and a machine deletes one that others have too.
        have, say = machines_with(session, job.model)  # those that say what they have are believed
        if len(same) == 1:
            kept -= say
        kept |= have
        if job.model_ahead_on is not None:
            kept.add(job.model_ahead_on)
    if job.model_id is not None:  # or got the model for one that waited
        ahead = sa.select(ComputeJob.model_ahead_on).where(
            ComputeJob.project_id == job.project_id,
            ComputeJob.model_id == job.model_id,
            ComputeJob.provider == job.provider,
            ComputeJob.model_ahead_on.is_not(None),
            ComputeJob.created_at >= now - KEPT_ON_MACHINES,
        )
        kept.update(set(session.scalars(ahead)) - say)
    if job.made_room_at is not None:  # what came to its machines before it gave them back needn't come again
        same_job = ComputeJob.id == job.id if job.cluster_id is None else ComputeJob.cluster_id == job.cluster_id
        had = (
            sa.select(ComputeInstance.provider_machine_id)
            .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
            .where(
                same_job,
                ComputeInstance.provider == job.provider,
                ComputeInstance.provider_machine_id.is_not(None),
                ComputeInstance.runner_started_at >= now - KEPT_ON_MACHINES,
            )
        )
        kept.update(session.scalars(had))
    return kept


def split_before(session: Session, cluster: ComputeCluster, *, now: datetime) -> ComputeCluster | None:
    """The project's last cluster that split the same model over as many machines: each number's layers may still be
    on the machine that had that number."""
    lead = cluster.members[0]
    if lead.model_id is None or not lead.model_split:
        return None
    return session.scalars(
        sa.select(ComputeCluster)
        .join(ComputeJob, ComputeJob.cluster_id == ComputeCluster.id)
        .where(
            ComputeCluster.id != cluster.id,
            ComputeCluster.project_id == cluster.project_id,
            ComputeCluster.machines == cluster.machines,
            ComputeCluster.created_at >= now - KEPT_ON_MACHINES,
            ComputeJob.cluster_number == 1,
            ComputeJob.model_id == lead.model_id,
            ComputeJob.model_split,
        )
        .order_by(ComputeCluster.created_at.desc())
        .limit(1)
    ).first()


def for_runner(store: ObjectStore, instance: ComputeInstance) -> dict[str, Any]:
    """Where the model's manifest and files are, for an hour. The runner asks again for later."""
    model = instance.job.model
    if model is None or not (model.ready or model.arriving):
        raise ValidationFailed({"model": "The job's model isn't stored any more."})
    return links(store, model)


def links(store: ObjectStore, model: StoredModel) -> dict[str, Any]:
    """Files that are stored in parts aren't in it (`krater.compute.model_parts.answer`)."""
    if model.repo is not None:
        prefix = f"{model.prefix}files/"
    else:
        prefix = runner_api.inputs_prefix(model.project_id) + model.name
    expires = runner_api.URL_EXPIRES_SECONDS
    return {
        "manifest": store.presign_download(model.manifest_key, expires=expires),
        "files": {
            f["name"]: store.presign_download(prefix + f["name"], expires=expires)
            for f in model.files
            if not f.get("part_bytes")
        },
    }


def clean_up(session: Session, store: ObjectStore, *, now: datetime) -> int:
    """Forget folders that no job used for long: only their manifest is Krater's own. Commits."""
    needed = sa.exists().where(ComputeJob.model_id == StoredModel.id, ComputeJob.state.not_in(FINISHED_JOB_STATES))
    old = list(
        session.scalars(
            sa.select(StoredModel).where(
                StoredModel.project_id.is_not(None),
                StoredModel.state == MODEL_READY,
                StoredModel.used_at < now - FOLDER_KEPT,
                ~needed,
            )
        )
    )
    for model in old:
        model_fetch.remove(session, store, model)
    # What a price check or a refused job left: its row was never written.
    known = {str(each) for each in session.scalars(sa.select(StoredModel.id))}
    for item in store.list_prefix("models/"):
        recent = item.last_modified is None or item.last_modified > now - timedelta(days=1)
        if not recent and item.key.split("/")[1] not in known:
            store.delete(item.key)
    return len(old)


__all__ = ["choose", "clean", "clean_up", "failed", "for_runner", "links", "start", "waiting"]
