"""The parts of a model's large files in the storage (docs/compute/models.md "In parts").

Each part is an object of its own, so machines can get it as soon as it is stored, and a download that ends goes on
after the last one. A file's parts come in order, and its row is written after the part.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import model_layout
from krater.models import StoredModel, StoredModelPart
from krater.models.stored_model import MODEL_FAILED
from krater.services.errors import ValidationFailed
from krater.storage import ObjectStore

#: The size of a part. Whole blocks of `model_layout.SUM_BLOCK`.
PART = 32 * 1024**2
#: How many a machine hears of at once.
MOST = 32
URL_SECONDS = 3600


def key(model: StoredModel, file_id: str, number: int) -> str:
    return f"{model.prefix}parts/{file_id}/{number:06d}"


def stored(session: Session, model: StoredModel, file_id: str) -> int:
    """How many parts of the file are there."""
    there = sa.select(sa.func.count()).select_from(StoredModelPart)
    return session.scalar(there.where(StoredModelPart.model_id == model.id, StoredModelPart.file_id == file_id))


def drop(session: Session, store: ObjectStore, model: StoredModel, file_id: str) -> None:
    """Forget the file's parts: they aren't what Hugging Face says. Commits, first: nobody gets one that is gone."""
    count = stored(session, model, file_id)
    session.execute(
        sa.delete(StoredModelPart).where(StoredModelPart.model_id == model.id, StoredModelPart.file_id == file_id)
    )
    session.commit()
    for number in range(count):
        store.delete(key(model, file_id, number))


def answer(session: Session, store: ObjectStore, model: StoredModel | None, asked: dict[str, Any]) -> dict[str, Any]:
    """The parts of the file `asked["file"]` from number `asked["first"]` on: where each is, for an hour, and the sums
    of its blocks. `coming`: more will come. Raises `ValidationFailed` when they never will."""
    first = asked.get("first")
    files = {model_layout.file_id(model.source, f): f for f in model.files if f.get("part_bytes")} if model else {}
    file = files.get(asked.get("file")) if isinstance(asked.get("file"), str) else None
    if file is None or not isinstance(first, int) or isinstance(first, bool) or not 0 <= first < 10**6:
        raise ValidationFailed({"file": "The job's model has no such file in parts."})
    rows = session.scalars(
        sa.select(StoredModelPart)
        .where(
            StoredModelPart.model_id == model.id,
            StoredModelPart.file_id == asked["file"],
            StoredModelPart.number >= first,
        )
        .order_by(StoredModelPart.number)
        .limit(MOST)
    ).all()
    total = -(-file["size"] // file["part_bytes"])
    if model.state == MODEL_FAILED:
        raise ValidationFailed({"model": f"Krater couldn't fetch the model. {model.error or ''}".strip()})
    if not rows and not (model.arriving and first < total):
        raise ValidationFailed({"model": "The job's model isn't stored any more."})
    return {
        "parts": [
            {
                "url": store.presign_download(key(model, row.file_id, row.number), expires=URL_SECONDS),
                "blocks": row.blocks,
            }
            for row in rows
        ],
        "coming": first + len(rows) < total,
    }


__all__ = ["MOST", "PART", "answer", "drop", "key", "stored"]
