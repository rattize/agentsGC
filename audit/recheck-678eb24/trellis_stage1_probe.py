"""Generate actual TRELLIS v1 text-conditioned sparse occupancy, using only stage 1.

Requires the public, pinned checkpoints staged in the separate model lab. The
official sparse-structure model, decoder and sampler are used directly. The
full pipeline initialization is skipped because mesh/render extensions are not
needed for this occupancy-only diagnostic. Never downloads weights at runtime.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import types
from pathlib import Path


def package(name: str, path: Path) -> None:
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module


def emit(payload: bytes, output: Path | None) -> None:
    inherited = os.environ.get("CREATION_WORKER_OUTPUT_FD")
    if inherited:
        header = json.dumps({"path": "voxel.json", "size": len(payload)}).encode()
        data = memoryview(struct.pack(">I", len(header)) + header + payload)
        while data:
            data = data[os.write(int(inherited), data):]
    elif output is not None:
        output.write_bytes(payload)
    else:
        raise ValueError("provide an output path or a native output descriptor")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--prompt", default="a simple wooden chair with four legs and a tall backrest")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    os.environ["ATTN_BACKEND"] = "sdpa"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    import torch
    from transformers import CLIPTextModel, AutoTokenizer

    source = args.lab / "TRELLIS" / "trellis"
    package("trellis", source)
    package("trellis.pipelines", source / "pipelines")
    from trellis import models
    from trellis.pipelines.samplers import FlowEulerGuidanceIntervalSampler

    weights = args.lab / "weights"
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable")
    free, _ = torch.cuda.mem_get_info()
    if free < 8 * 1024**3:
        raise RuntimeError("insufficient free VRAM for isolated probe")
    torch.cuda.set_per_process_memory_fraction(0.50)
    torch.manual_seed(args.seed)

    with torch.inference_mode():
        clip_path = weights / "clip-vit-large-patch14-text-only"
        tokenizer = AutoTokenizer.from_pretrained(clip_path, local_files_only=True)
        text = CLIPTextModel.from_pretrained(clip_path, local_files_only=True).eval().cuda()
        tokens = tokenizer([args.prompt, ""], max_length=77, padding="max_length", truncation=True, return_tensors="pt")
        embeddings = text(input_ids=tokens.input_ids.cuda()).last_hidden_state
        flow_prefix = weights / "trellis-text-base/ckpts/ss_flow_txt_dit_B_16l8_fp16"
        decoder_prefix = weights / "trellis-shared-decoder/ckpts/ss_dec_conv3d_16l8_fp16"
        flow = models.from_pretrained(str(flow_prefix)).eval().cuda()
        decoder = models.from_pretrained(str(decoder_prefix)).eval().cuda()
        config = json.loads((weights / "trellis-text-base/pipeline.json").read_text())["args"]["sparse_structure_sampler"]
        sampler = FlowEulerGuidanceIntervalSampler(**config["args"])
        res = flow.resolution
        noise = torch.randn(1, flow.in_channels, res, res, res, device="cuda")
        latents = sampler.sample(flow, noise, cond=embeddings[:1], neg_cond=embeddings[1:], **config["params"], verbose=False).samples
        occupancy = decoder(latents)
        coords = torch.argwhere(occupancy[0, 0] > 0).cpu().tolist()
        width = occupancy.shape[-1]

    assert 0 < len(coords) <= 65536, len(coords)
    # Convert native Z-up occupancy indices to the Studio right-handed Y-up
    # convention, assuming a unit-sized bounding cube for the smoke test.
    cells = sorted([[x, z, width - 1 - y, 0] for x, y, z in coords])
    document = {"version": 1, "unit": "m", "representation": "unknown", "voxel_size": 1 / width,
                "origin": [-0.5, -0.5, -0.5], "dimensions": [width, width, width],
                "palette": [{"rgba": [190, 150, 108, 255]}], "cells": cells}
    emit(json.dumps(document, separators=(",", ":"), allow_nan=False).encode(), args.output)
    print(f"TRELLIS stage 1: {width}^3; {len(cells)} occupied cells; peak allocated CUDA {torch.cuda.max_memory_allocated()//2**20} MiB", flush=True)


if __name__ == "__main__":
    main()
