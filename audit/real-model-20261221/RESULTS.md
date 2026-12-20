# Real model generation experiment — 2026-12-21

Application HEAD: a14157d (implementation 678eb24). Production application code
was not changed. The experiments used a sibling model lab, existing ComfyUI
Python packages read-only, separately installed lab dependencies, local pinned
weights, and offline inference on an RTX 3090. Existing Stable Sound Docker was
not contacted or stopped. Docker socket access was denied; GPU process IDs
observed before the experiments were still present afterward. Free VRAM was
22,854 MiB before and 22,929 MiB after. This observation is not an exclusive
GPU lifecycle or Stable Sound health acceptance test.

| Model | Verified output | Peak PyTorch allocated GPU memory | Cold elapsed |
|---|---|---:|---:|
| Irodori TTS v5 Small | 5.6 s mono WAV, 48 kHz, finite non-silent data, 537,644 bytes | 4,689 MiB | 6.1 s |
| TRELLIS.2-4B sparse structure | 64³, 13,360 unique occupied cells, 167,913-byte Studio voxel JSON | 2,714 MiB | 16.82 s |
| Kimodo-SOMA-RP-v1.2 | 120 frames, 77 joints, 30 fps, finite nonconstant joint coordinates, NPZ and BVH | 1,156 MiB | 15.21 s |

The GPU allocation metric excludes non-PyTorch usage and external process VRAM.
Kimodo ran Llama 3 and the LLM2Vec adapters on the CPU; the diffusion model
executed 100 steps on GPU. Each of the two 448-tensor LLM2Vec adapters was
checked against its original safetensors before use. The official C++ motion
correction extension was built in an isolated lab directory and used in the
final successful run. BVH export was verified at 120 frames with the required
PyGLM and SpatialTransform dependencies.

TRELLIS.2 used an official transparent crown example, DINOv3, the official
stage-one 12-step sampler and shared sparse structure decoder. The diagnostic
bypasses the full pipeline import and aliases the nested transformer layer
list for the newer Transformers API. This preserves the stage-one calculations.
The color, normalized metric scale and axis conversion are explicit
diagnostic assumptions. Full high-resolution structured-latent mesh and
PBR texture decoding, native O-Voxel output, and RMBG preprocessing were
not tested. The required CUDA extensions flex_gemm, cumesh and o_voxel
are absent; local nvcc is CUDA 12.4 while the existing torch build is cu130.

Irodori used an invented voice description and a synthetic test sentence.
The model was run in BF16 on GPU and its DACVAE codec in FP32 on GPU.
The first generation reached audio output but the default save function
required TorchCodec; the lab probe used SoundFile to serialize the same
kind of generated waveform on its successful rerun. The optional
SilentCipher package/model was absent, so the diagnostic audio is unwatermarked.

Both the actual WAV and actual voxel JSON passed import into a disposable
Studio store (HTTP 201, contract Asset validation), byte-identical REST
content retrieval, and matching SHA-256 from a real stdio MCP get_asset call.
This is an import/asset interoperability smoke test; model-specific production
adapters and motion NPZ/BVH contract support remain separate integration work.
A16 managed systemd/GPU lifecycle remains unverified.

## Reproduction

The model lab is located at `../creation-studio-model-lab`.
The pinned source revisions are:

- Aratako/Irodori-TTS: 883a3ae070f29bee939586025c37f7f68f4d9bd7
- facebookresearch/dacvae: 414c20785fc3a28373073ea8ef7a1316eeeaca6e
- microsoft/TRELLIS.2: 75fbf0183001ed9876c8dbb35de6b68552ee08bd
- nv-tlabs/kimodo: e1c219c99b4b94ba48be1fb6a1cbc64ecee4c954
- LLM2Vec MNTP adapter: 31474e395ada192e8ed1586db6be79fb3b70c9c0
- LLM2Vec supervised adapter: baa8ebf04a1c2500e61288e7dad65e8ae42601a7

The lab contains standalone probes `irodori_probe.py`,
`trellis2_stage1_probe.py`, and `kimodo_verified_probe.py`. The exact
artifact digests for these final runs are:

- irodori-v5-small-probe.wav: a54f51683fa18ee6cd59e4ce750178824ed2149721763c659ab9d91e064c441f
- trellis2-stage1.voxel.json: 19d37e076c104152997fec44609608a24ed6479aa58828c7387d145eaae9246b
- kimodo-v1.2-probe.npz: b0a699861ab7903455d1a7a64a5687e20f5b4a7ca122fdd0d954045da1bbcc30
- kimodo-v1.2-probe.bvh: b9700b84b92688442d603d73e7cb993b4ffc8385b2741ae03356e94b8570909e

```bash
lab=$(realpath ../creation-studio-model-lab)
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_IMPLICIT_TOKEN=1 PYTHONDONTWRITEBYTECODE=1
PYTHONPATH="$lab/deps:$lab/DACVAE:$lab/Irodori-TTS" ~/ComfyUI/.venv/bin/python -B -u "$lab/irodori_probe.py"
PYTHONPATH="$lab/deps" ~/ComfyUI/.venv/bin/python -B -u "$lab/trellis2_stage1_probe.py"
PYTHONPATH="$lab/kimodo-build/installed/python:$lab/kimodo-deps:$lab/deps:$lab/Kimodo" ~/ComfyUI/.venv/bin/python -B -u "$lab/kimodo_verified_probe.py"
```

Preview outputs remain outside Git in the lab:
`irodori-v5-small-probe.wav`, `trellis2-stage1-preview.png`,
`kimodo-v1.2-preview.gif`, `kimodo-v1.2-probe.bvh`.
