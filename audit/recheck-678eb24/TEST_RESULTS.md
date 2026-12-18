# Independent test results

Linux x86_64, Python 3.12.16, Node 22.14.0, RTX 3090 24,576 MiB.
Standard software tests used offline dependencies and disposable stores.
Hardware experiment used the separate lab and existing ComfyUI Python packages
without modifying the environment.

## Software commands

| Command | Observed result |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1028 passed, 4 skipped, 2 warnings, 327.12 s |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16,17,18,19}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 143 passed, 93.87 s |
| `cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 123 passed, 5.16 s |
| `cd web && npm run typecheck && npm run build && npm test` | OK, 54 passed; Vite chunk warning |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed, 59.50 s, both browsers and sizes |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | OK |
| `git diff --check 3995d48..b93a7b3` | OK |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck19_regressions.py tests/integration/test_recheck18_regressions.py tests/integration/test_recheck13_regressions.py -k 'aj01 or ai01 or ai02 or ad04'` | 10 passed, 6 deselected, 1.73 s |

The four standard skips are opt-in browser tests, which passed separately.

## Lab provenance and reproducibility

Relative to repository root, set `lab=$(realpath ../creation-studio-model-lab)`.
Inference uses `~/ComfyUI/.venv/bin/python` (torch 2.14.1+cu130) without resolving
the virtual-environment executable symlink. All downloaded files remain in the lab.

- TRELLIS code: 193e0502b5cb3eb5997ec457d5340e95d09b158e.
- microsoft/TRELLIS-text-base: f8e8cf00c40d53dea26b718e49169ce83cf24c67,
  stage-one flow JSON and safetensors and pipeline JSON.
- microsoft/TRELLIS-image-large: 25e0d31ffbebe4b5a97464dd851910efc3002d96,
  shared stage-one decoder JSON and safetensors.
- Public openai/clip-vit-large-patch14: tokenizer/config and losslessly extracted
  text tensors; see download_clip_text.py. 197 tensors, 492,242,536 tensor bytes,
  reconstructed file SHA-256 71c10601ece1342fede0300fb88db71c09ece8be491b71875d18b9799a5e6c15.
- Motius code: e63147c36cdd5cec4169553c8778e5c064e160cd.
- ZeyuLing/Motius-MDM-HumanML3D: 2a816ea0c847f9cc5c908ba0cda76e71df7a31fe,
  model/clip safetensors, Mean.npy, Std.npy and JSON config/index.
- OpenAI CLIP source: a1d071733d7111c9c014f024669f959182114e33.
- Lab-targeted Python dependencies: easydict, ftfy, wcwidth, mmengine, addict, yapf,
  termcolor, rich, peft, platformdirs, markdown-it-py, mdurl, pygments, matplotlib,
  contourpy, cycler, fonttools, kiwisolver, pyparsing.

Commands after pre-staging checkpoints/dependencies:

```bash
PYTHONPATH="$lab/deps" PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  ~/ComfyUI/.venv/bin/python -B -u audit/recheck-678eb24/trellis_stage1_probe.py \
  --lab "$lab" --output "$lab/trellis-stage1.voxel.json"
UV_OFFLINE=1 PYTHONPATH=. .venv/bin/python -u audit/recheck-678eb24/real_voxel_workflow.py \
  --lab "$lab" --python ~/ComfyUI/.venv/bin/python
PYTHONPATH="$lab/deps:$lab/Motius:$lab/CLIP" PYTHONDONTWRITEBYTECODE=1 \
  ~/ComfyUI/.venv/bin/python -B -u audit/recheck-678eb24/motion_probe.py --lab "$lab"
PYTHONPATH="$lab/deps" PYTHONDONTWRITEBYTECODE=1 \
  ~/ComfyUI/.venv/bin/python -B -u audit/recheck-678eb24/render_probe.py --lab "$lab"
```

Observed results:

- TRELLIS stage 1: 64³; 8,234 occupied cells; peak allocated CUDA 1,078 MiB.
- Native job states: PREPARING, RUNNING, POST_PROCESSING, SUCCEEDED; 106,160 bytes.
- REST import/content and live stdio MCP get/inspect: PASS.
- Standalone and worker voxel outputs SHA-256:
  6d5ecdee90de22ab500d40024b5c8e8608592df8de913190af74e4b0669d4859.
- MDM: 80 frames, 22 joints, 20 fps, finite coordinates; peak CUDA 433 MiB.
- MDM NPZ SHA-256: 69129d420e37ab6fa52d2c64752e249cabf169c33559a578fe6c50d03aefe6a2.
- Actual NPZ REST import: 415 UNSUPPORTED_MEDIA (expected by current allowlist).
- Visual output: trellis-preview.png, mdm-preview.gif. Visual occupancy checked.
- GPU before probes: 22,384 MiB free, 32 C; after: 22,372 MiB free, 26 C.
  Other processes were not disturbed; these snapshots cannot establish exclusive ownership.

Diagnostic setup corrections: first native job failed WORKER_CRASH because the
initial diagnostic resolved the venv Python symlink; corrected the harness to
use the venv path and reran successfully. Initial motion package installation
failed because legacy CLIP build setup required pkg_resources, then the lab
used pinned CLIP source directly and installed missing lab-only dependencies.
The first NPZ request asserted 422 incorrectly; the observed 415 is the
contract-appropriate unsupported format response and a corrected assertion passed.

Gated model dependencies returned 403 GatedRepoError using existing configured
Hub authentication. No credentials are stored in the audit. Existing production
Stable Audio was not contacted, stopped or reconfigured. A16 real managed GPU
lifecycle, physical ENOSPC/power loss, product-specific MCP clients, CI and real
SSH/TLS remain unverified.

The original untracked audit/recheck-2bac20c/verify.py remained unchanged:
dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24.
