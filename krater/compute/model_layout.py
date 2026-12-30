"""What is in a model's files, and which machine needs which part (docs/compute/models.md).

A `.safetensors` file is a length, a JSON header that says where each tensor is, and the tensors. So a stretch of the
file with one layer's tensors, behind a header of its own, is again a whole `.safetensors` file. Krater cuts each file
into such pieces, on paper: the stored file stays as it is, and a machine asks for the stretches that it needs.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

#: The longest header that Krater reads. The largest public models' files have about 1 MB.
MAX_HEADER_BYTES = 32 * 1024**2
#: The machines of a site pass a file on in blocks of this size, and check each. The runner holds one for each file that
#: comes.
SUM_BLOCK = 8 * 1024**2
#: Smaller files come from storage each time (`keepFrom` in runner/weights.go), so they have no sums of blocks.
SUMS_FROM = SUM_BLOCK
#: A file with no order in it isn't cut into more pieces than this.
MAX_PIECES = 2_000
#: The number of a layer in a tensor's name: `model.layers.12.mlp...`, `transformer.h.3...`.
_LAYER = re.compile(r"^(?P<stack>(?:.*\.)?(?:layers|h|blocks|layer))\.(?P<number>\d{1,4})\.")
_NAME = re.compile(r"[A-Za-z0-9._ +=@,~-]+")
_INDEX = "model.safetensors.index.json"

#: Weights in other formats. A model that has `.safetensors` files doesn't need them, and loading a pickle runs code.
_OTHER_WEIGHTS = (
    *(".bin", ".pt", ".pth", ".ckpt", ".gguf", ".ggml", ".onnx", ".onnx_data", ".h5", ".msgpack", ".tflite", ".pkl"),
    *(".npz", ".mlmodel", ".pb", ".ot", ".nemo", ".tar", ".zip", ".gz", ".7z", ".llamafile"),
)
#: Pictures and the like, which no program loads.
_SKIPPED = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf", ".mp4", ".mp3", ".wav", ".gitattributes")
#: Configuration, tokenizers, code: small files that come along.
MAX_SIDE_FILE_BYTES = 100 * 1000**2


class Unusable(Exception):
    """The model can't be used as it is. The message is for its team."""


def usable_name(name: str) -> bool:
    parts = name.split("/")
    return len(name) <= 300 and all(_NAME.fullmatch(p) and p not in (".", "..") and p == p.strip() for p in parts)


def named_files(names: Collection[str], only: str) -> list[str]:
    """The files of a repository that `only` names: one, or several with commas between, in an order of their own so
    that the same ones are the same model. Raises `Unusable`."""
    if only in names:  # a file's name may have a comma in it
        return [only]
    parts = sorted({part.strip() for part in only.split(",")} - {""})
    if missing := [part for part in parts if part not in names] or ([] if parts else [only]):
        raise Unusable(f"It has no file {', '.join(missing)}.")
    return parts


def wanted(files: Iterable[tuple[str, int]], only: str | None = None) -> list[str]:
    """Which of a repository's files a job gets: its `.safetensors` files and the small files beside them, or with
    `only` the ones it names (`named_files`) and the small files. Raises `Unusable`."""
    sizes = {name: size for name, size in files if usable_name(name)}
    small = {
        name
        for name, size in sizes.items()
        if size <= MAX_SIDE_FILE_BYTES
        and not name.lower().endswith((*_OTHER_WEIGHTS, *_SKIPPED, ".safetensors"))
        and not name.startswith("original/")
    }
    if only is not None:
        return sorted(small - {_INDEX} | set(named_files(sizes, only)))
    weights = [name for name in sizes if name.endswith(".safetensors")]
    if "model_index.json" in sizes:  # a pipeline of several models, each in its folder
        weights = [name for name in weights if ".fp16." not in name and ".non_ema." not in name and "/" in name]
    else:
        root = [name for name in weights if "/" not in name]
        # Some repositories have the same weights twice, in another maker's layout.
        usual = [name for name in root if re.fullmatch(r"(pytorch_)?model(-\d+-of-\d+)?\.safetensors", name)]
        weights = usual or root
    if not weights:
        others = sorted((n for n in sizes if n.endswith(".gguf")), key=lambda n: sizes[n])
        if others:
            named = ", ".join(others[:3])
            raise Unusable(f"It has no .safetensors files. Name one of its files after a colon, such as "
                           f":{others[0]}"
                           f" (it has {named}{' and more' if len(others) > 3 else ''}).")  # fmt: skip
        raise Unusable("It has no .safetensors files, the only format that Krater fetches by itself.")
    return sorted(small | set(weights))


@dataclass(frozen=True)
class Tensor:
    name: str
    start: int  # from the first byte after the header
    end: int
    said: dict[str, Any]


class BlockSums:
    """The sums of a file's blocks, from its bytes in order."""

    def __init__(self) -> None:
        self.done: list[str] = []
        self._sum, self._have = hashlib.sha256(), 0

    def update(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            part = view[: SUM_BLOCK - self._have]
            self._sum.update(part)
            self._have, view = self._have + len(part), view[len(part) :]
            if self._have == SUM_BLOCK:
                self._end()

    def _end(self) -> None:
        self.done.append(self._sum.hexdigest())
        self._sum, self._have = hashlib.sha256(), 0

    def finish(self) -> list[str]:
        if self._have:
            self._end()
        return self.done


def header_length(first: bytes) -> int:
    """How long the header is, from the file's first 8 bytes."""
    if len(first) < 8:
        raise Unusable("One of its .safetensors files is cut off.")
    length = int.from_bytes(first[:8], "little")
    if not 2 <= length <= MAX_HEADER_BYTES:
        raise Unusable("One of its .safetensors files isn't one.")
    return length


def tensors(header: bytes, data_bytes: int) -> tuple[list[Tensor], dict[str, Any]]:
    """The tensors in the order in which they lie in the file, and the file's own remarks."""
    try:
        said = json.loads(header)
        remarks = said.pop("__metadata__", None) or {}
        found = [
            Tensor(name, each["data_offsets"][0], each["data_offsets"][1], each)
            for name, each in said.items()
            if isinstance(each["dtype"], str) and isinstance(each["shape"], list)
        ]
        found.sort(key=lambda t: (t.start, t.end))
        at = 0
        for each in found:
            if type(each.start) is not int or type(each.end) is not int or each.start != at or each.end < each.start:
                raise ValueError
            at = each.end
        if at != data_bytes or len(found) != len(said) or not isinstance(remarks, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
        raise Unusable("One of its .safetensors files is damaged.") from None
    return found, remarks


def stack_of(names: Iterable[tuple[str, int]]) -> str | None:
    """The model's main stack of layers: the one with the most bytes. A model that also sees has a smaller second."""
    weight: Counter[str] = Counter()
    for name, size in names:
        if match := _LAYER.match(name):
            weight[match["stack"]] += size
    return weight.most_common(1)[0][0] if weight else None


def layer_of(name: str, stack: str | None) -> int | None:
    match = _LAYER.match(name)
    return int(match["number"]) if match and match["stack"] == stack else None


@dataclass(frozen=True)
class Piece:
    """A stretch of a stored file. With a `header` it is a `.safetensors` file of its own."""

    file: str
    name: str  # what the job sees
    start: int
    end: int
    header: str | None = None


def cut(file: str, header: bytes, size: int) -> list[Piece]:
    """The pieces of a `.safetensors` file: one for each stretch of one layer's tensors, in the file's order."""
    base = 8 + len(header)
    found, remarks = tensors(header, size - base)
    stretches: list[list[Tensor]] = []
    last: object = object()
    for each in found:
        match = _LAYER.match(each.name)
        group = (match["stack"], match["number"]) if match else None
        if not stretches or group != last:
            stretches.append([])
        stretches[-1].append(each)
        last = group
    if len(stretches) > MAX_PIECES or not found:
        stretches = [found] if found else []
    stem = file.removesuffix(".safetensors")
    pieces = []
    for number, stretch in enumerate(stretches):
        first = stretch[0].start
        said: dict[str, Any] = {"__metadata__": remarks} if remarks else {}
        for each in stretch:
            said[each.name] = {**each.said, "data_offsets": [each.start - first, each.end - first]}
        text = json.dumps(said, separators=(",", ":"))
        text += " " * (-len(text.encode()) % 8)  # the data starts at a multiple of 8, as the format asks
        pieces.append(
            Piece(
                file=file,
                name=file if len(stretches) == 1 else f"{stem}.part{number:04d}.safetensors",
                start=base + first,
                end=base + stretch[-1].end,
                header=text,
            )
        )
    return pieces


def _names(header: str | None) -> list[tuple[str, int]]:
    """The tensors that a piece's header names, and their sizes."""
    said = json.loads(header) if header else {}
    return [(n, t["data_offsets"][1] - t["data_offsets"][0]) for n, t in said.items() if n != "__metadata__"]


def manifest(
    files: list[dict[str, Any]],
    done: dict[str, list[dict[str, Any]]],
    *,
    source: str,
    sums: dict[str, list[str]] | None = None,
) -> tuple[dict[str, Any], int | None]:
    """What a machine is told about the model, and how many layers it has (None: it can't be split). A machine that
    needs all of it gets the `files`, as they are; one with a share of the layers gets `pieces`.
    `sums` are those of the files' blocks of `SUM_BLOCK` bytes."""
    every = [(piece, _names(piece["header"])) for file in files for piece in done[file["name"]]]
    stack = stack_of((name, size) for _, names in every for name, size in names)
    numbers: set[int] = set()
    mixed = False
    pieces = []
    for piece, names in every:
        layers = {layer_of(name, stack) for name, _ in names}
        mixed = mixed or len(layers) > 1
        layer = next(iter(layers)) if len(layers) == 1 else None
        if layer is not None:
            numbers.add(layer)
        pieces.append({**piece, "layer": layer})
    count = len(numbers)
    whole = not mixed and count > 1 and numbers == set(range(count))
    if not whole:
        for piece in pieces:
            piece["layer"] = None
    every_file = [
        {
            key: value
            for key, value in as_done(
                Piece(each["name"], each["name"], 0, each["size"]), sha256=each.get("sha256"), source=source
            ).items()
            if key in ("id", "name", "end", "sha256")
        }
        for each in files
    ]
    for each, file in zip(every_file, files, strict=True):
        if file.get("part_bytes"):  # with the sums that come with its parts
            each.update(part_bytes=file["part_bytes"], block_bytes=SUM_BLOCK)
        if blocks := (sums or {}).get(each["name"]):
            each.update(block_bytes=SUM_BLOCK, blocks=blocks)
    layers = count if whole else None
    return {"version": 1, "layers": layers, "files": every_file, "pieces": pieces}, layers


def file_id(source: str, file: dict[str, Any]) -> str:
    """The `id` of a whole file of the model with this `source`."""
    return as_done(Piece(file["name"], file["name"], 0, file["size"]), sha256=file.get("sha256"), source=source)["id"]


def as_done(piece: Piece, *, sha256: str | None, source: str) -> dict[str, Any]:
    """How `StoredModel.done` keeps a piece. Its `id` names the file that a machine keeps: the same bytes, or for a
    team's own files, whose sum Krater doesn't know, the same place in the same version."""
    what = f"{sha256 or source}\n{piece.file}\n{piece.start}-{piece.end}\n{piece.header or ''}"
    return {
        "id": hashlib.sha256(what.encode()).hexdigest(),
        "file": piece.file,
        "name": piece.name,
        "start": piece.start,
        "end": piece.end,
        "header": piece.header,
        "sha256": sha256,
    }


def partition(layers: int, machines: int) -> list[int]:
    """How many layers each machine gets: as even as it goes."""
    return [layers * (n + 1) // machines - layers * n // machines for n in range(machines)]


def bytes_for(manifest_: dict[str, Any], *, number: int, machines: int) -> int:
    """What machine `number` (from 1) of a split model stores."""
    split = partition(manifest_["layers"], machines)
    first = sum(split[: number - 1])
    return sum(
        piece["end"] - piece["start"]
        for piece in manifest_["pieces"]
        if (
            first <= piece["layer"] < first + split[number - 1]
            if piece["layer"] is not None
            else number in (1, machines)
        )
        or not piece["header"]
    )
