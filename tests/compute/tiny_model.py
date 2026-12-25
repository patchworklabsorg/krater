"""Small models as Hugging Face stores them, for tests: `.safetensors` files with layers, and small files."""

from __future__ import annotations

import json


def safetensors(tensors: dict[str, bytes], metadata: dict[str, str] | None = None) -> bytes:
    said, data = {"__metadata__": metadata or {"format": "pt"}}, b""
    for name, content in tensors.items():
        said[name] = {"dtype": "U8", "shape": [len(content)], "data_offsets": [len(data), len(data) + len(content)]}
        data += content
    header = json.dumps(said).encode()
    header += b" " * (-len(header) % 8)
    return len(header).to_bytes(8, "little") + header + data


def read(content: bytes) -> dict[str, bytes]:
    """What a program that loads the file finds in it."""
    length = int.from_bytes(content[:8], "little")
    said = json.loads(content[8 : 8 + length])
    said.pop("__metadata__", None)
    data = content[8 + length :]
    assert max((t["data_offsets"][1] for t in said.values()), default=0) == len(data)
    return {name: data[slice(*t["data_offsets"])] for name, t in said.items()}


def tensors_of(layers: int, size: int = 500) -> dict[str, bytes]:
    """In the order that real files have: by name, so layer 10 comes before layer 2."""
    every = {"lm_head.weight": b"H" * size, "model.embed_tokens.weight": b"E" * size, "model.norm.weight": b"N" * 8}
    for n in range(layers):
        every[f"model.layers.{n}.mlp.weight"] = bytes([n]) * size
        every[f"model.layers.{n}.self_attn.weight"] = bytes([100 + n]) * size
    return dict(sorted(every.items()))


def model(layers: int = 12, files: int = 3, size: int = 500) -> dict[str, bytes]:
    every = list(tensors_of(layers, size).items())
    share = -(-len(every) // files)
    out, where = {"config.json": b'{"model_type": "tiny"}', "tokenizer.json": b"{}", "README.md": b"# Tiny"}, {}
    for number in range(files):
        name = f"model-{number + 1:05d}-of-{files:05d}.safetensors"
        part = dict(every[number * share : (number + 1) * share])
        out[name] = safetensors(part)
        where |= dict.fromkeys(part, name)
    out["model.safetensors.index.json"] = json.dumps({"metadata": {}, "weight_map": where}).encode()
    return out
