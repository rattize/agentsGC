# Independent recheck and real-model feasibility gate

Implementation: `678eb24e406ab03d2a688c6b16d0ad185fe97de7`. Starting documentation HEAD: `b93a7b3`.

## Software gate

AJ01 and QA01 pass independent review. The direct cleanup path requests native
stop before waiting for the monitor. The new regressions observe actual child
reaping while the monitor scan is held, continued staging/reservation ownership,
store-lock refusal of a successor, cleanup, and fence reuse. QA01 waits for
tracked cleanup after public success, retaining the previous cleanup assertions.
No additional release-blocking software regression was established in this
focused recheck. The entire standard, integration, MCP, frontend and browser
gates passed independently; see TEST_RESULTS.md.

## Actual model execution

The operator authorized necessary public model downloads for this separate
experiment. Models, extra dependencies and generated outputs reside outside the
Studio repository, in the sibling `creation-studio-model-lab` directory. Existing
services and inference environments were not changed. The lightweight probes
reuse the existing Python/CUDA packages read-only, with lab-local dependencies.
They use local weights and offline inference.

| Probe | Status | Evidence |
|---|---|---|
| Microsoft TRELLIS v1 text-conditioned sparse-structure stage | PASS | RTX 3090; 64³ occupancy, 8,234 occupied cells, 1,078 MiB peak CUDA tensor allocation; standalone and native worker independently produced identical output |
| Studio native generation path | PASS (fixture GPU controller and catalog) | PREPARING → RUNNING → POST_PROCESSING → SUCCEEDED, actual GPU child, framed artifact, 106,160 bytes |
| REST and actual MCP access to the real voxel | PASS | Import as non-mock asset, byte-identical content, matching SHA-256 from live stdio get_asset, successful inspect_asset |
| MDM HumanML3D motion (Motius repackaging) | PASS | Actual RTX 3090 inference, 80 frames at 20 fps, 22 joints, finite coordinates and nonzero temporal motion, 433 MiB peak CUDA tensor allocation |
| Studio motion NPZ registration | NOT IMPLEMENTED (planned later) | Real NPZ import returned 415 UNSUPPORTED_MEDIA; docs/ASSET_SPEC.md explicitly defers NPZ |
| Microsoft TRELLIS.2 | NOT VERIFIED | Required DINOv3 and RMBG-2.0 repositories denied access (403 GatedRepoError); no gated weights downloaded |
| NVIDIA Kimodo | NOT VERIFIED | Required Meta Llama 3 8B Instruct text encoder denied access (403 GatedRepoError); no gated weights downloaded |
| A16 hardware lifecycle | NOT VERIFIED | No production systemd ownership, NVML-linked runtime admission, warm reuse, idle unload or operational Stable Audio tests in this experiment |

The TRELLIS experiment calls the official stage-one structure flow and decoder,
with public CLIP text weights and SDPA. The later structured latent appearance,
material and mesh stages are outside this probe. The voxel uses a neutral
palette, a unit cube scale assumption and a Z-up to Y-up coordinate conversion.
It is genuine generated occupancy, with no measured physical scale or material
properties. MDM is a different motion architecture from Kimodo, and the weights
were a community safetensors repackaging rather than an official Kimodo release.
Motion quality and retargeting were not acceptance-tested.

Peak CUDA allocation is a PyTorch metric, not total process VRAM consumption,
and cannot by itself set production admission limits. The isolated worker
experiment used the real native process boundary but a simulated GPU controller
and a substituted mock adapter run method. It is not a production adapter.
The original app factory currently provides mock and Stable Audio adapters.

## Readiness

- Personal use with mock backends: READY WITH LIMITATIONS (hardware-independent
  gates passed; private operational deployment still requires its own check).
- Stable Audio: NOT VERIFIED against the existing production service.
- Additional local models: READY WITH LIMITATIONS for adapter development and
  isolated inference; production registration and A16 are still required.
- Autonomous agents: READY WITH LIMITATIONS for the verified software workflow
  and isolated MCP process, subject to operational GPU/credential acceptance.
- Remote access: NOT VERIFIED for SSH/TLS and real network deployment.

The next integration should be a dedicated TRELLIS stage-one adapter, with
explicit checkpoint identity, prompt/seed schema, coordinate conversion and
real measured admission/timeout budgets. Motion needs an approved artifact
format and inspection contract before exposing MDM as a first-class Studio
model. A16 remains a separate operator-approved acceptance procedure.

## Sources

- https://github.com/microsoft/TRELLIS
- https://huggingface.co/microsoft/TRELLIS-text-base
- https://github.com/microsoft/TRELLIS.2
- https://huggingface.co/microsoft/TRELLIS.2-4B
- https://github.com/nv-tlabs/kimodo
- https://research.nvidia.com/labs/sil/projects/kimodo/docs/getting_started/installation.html
- https://github.com/GuyTevet/motion-diffusion-model
- https://github.com/ZeyuLing/Motius
- https://huggingface.co/ZeyuLing/Motius-MDM-HumanML3D
