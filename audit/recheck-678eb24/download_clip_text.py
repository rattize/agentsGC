"""Stage the text-only tensors from a pinned public OpenAI CLIP checkpoint.

The TRELLIS occupancy stage uses CLIPTextModel, so vision tensors are not
needed. Read the official safetensors header and download the public byte
ranges for its text tensors. Keep the source revision and tensor names intact.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import shutil
import struct
import urllib.request
from pathlib import Path

REVISION = "32bd64288804d66eefd0ccbe215aa642df71cc41"
URL = f"https://huggingface.co/openai/clip-vit-large-patch14/resolve/{REVISION}/model.safetensors"


def download_range(start: int, end: int, target: Path | None = None) -> bytes:
    length = end - start + 1
    if target is not None and target.exists() and target.stat().st_size == length:
        return b""
    request = urllib.request.Request(URL, headers={"Range": f"bytes={start}-{end}"})
    with urllib.request.urlopen(request, timeout=45) as response:
        assert response.status == 206
        assert response.headers.get("Content-Range", "").startswith(f"bytes {start}-{end}/")
        if target is None:
            data = response.read(length)
            assert len(data) == length
            return data
        temporary = target.with_suffix(".incomplete")
        remaining = length
        with temporary.open("wb") as output:
            while remaining:
                data = response.read(min(remaining, 1024 * 1024))
                if not data:
                    raise IOError("download truncated")
                output.write(data)
                remaining -= len(data)
        temporary.replace(target)
        print(f"CLIP range complete: {length / 2**20:.1f} MiB", flush=True)
        return b""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("lab", type=Path)
    args = parser.parse_args()
    root = args.lab / "weights"
    source = root / "clip-vit-large-patch14"
    target = root / "clip-vit-large-patch14-text-only"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("config.json", "merges.txt", "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json", "vocab.json"):
        shutil.copyfile(source / name, target / name)
    header_length = struct.unpack("<Q", download_range(0, 7))[0]
    header = json.loads(download_range(8, 7 + header_length))
    tensors = sorted(((key, value) for key, value in header.items() if key.startswith("text_model.")),
                     key=lambda item: item[1]["data_offsets"][0])
    assert tensors
    first = tensors[0][1]["data_offsets"][0]
    last = tensors[-1][1]["data_offsets"][1]
    base = 8 + header_length
    chunks = []
    chunk_size = 64 * 1024**2
    for start in range(first, last, chunk_size):
        end = min(start + chunk_size, last)
        chunks.append((base + start, base + end - 1, target / f"range-{start}.part"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(download_range, start, end, path) for start, end, path in chunks]
        for future in futures:
            future.result()
    span = target / "text-span.tmp"
    with span.open("wb") as stream:
        for _, _, path in chunks:
            with path.open("rb") as part:
                shutil.copyfileobj(part, stream)
    new_header = {"__metadata__": header.get("__metadata__", {"format": "pt"})}
    position = 0
    for key, tensor in tensors:
        begin, end = tensor["data_offsets"]
        new_header[key] = {**tensor, "data_offsets": [position, position + end - begin]}
        position += end - begin
    encoded = json.dumps(new_header, separators=(",", ":")).encode()
    encoded += b" " * ((-len(encoded)) % 8)
    output = target / "model.safetensors"
    with output.open("wb") as model, span.open("rb") as original:
        model.write(struct.pack("<Q", len(encoded)))
        model.write(encoded)
        for _, tensor in tensors:
            begin, end = tensor["data_offsets"]
            original.seek(begin - first)
            remaining = end - begin
            while remaining:
                data = original.read(min(remaining, 1024 * 1024))
                assert data
                model.write(data)
                remaining -= len(data)
    with output.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (target / "source.json").write_text(json.dumps({"source_revision": REVISION, "sha256": digest, "text_tensors": len(tensors), "bytes": position}, indent=2))
    span.unlink()
    for _, _, path in chunks:
        path.unlink()
    print(f"Public CLIP text subset: {len(tensors)} tensors, {position} bytes, sha256={digest}", flush=True)


if __name__ == "__main__":
    main()
