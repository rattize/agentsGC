# OpenCode remediation prompt — A16-D01 shared GPU admission

Read AGENTS.md, docs/GPU_LIFECYCLE.md, docs/ACCEPTANCE_TESTS.md,
docs/IMPLEMENTATION_PLAN.md and audit/a16-live/DESIGN_FINDING.md.
The implementation complies with the original requirement, but physical
acceptance proved that the requirement blocks desktop use with seven external
compute contexts and more than 22,000 MiB free on a 24-GiB RTX 3090.

First propose and document the explicit configuration and policy change
through the repository's specification change process. Preserve strict
external-context exclusion as an available policy and implement an opt-in
shared policy with evidence-based capacity and thermal admission. Obtain
the required spec-change approval before changing the frozen baseline.
Do not silently weaken the existing strict-policy tests.

After the specification is approved, assign owners to Runtime/config,
Core wiring if needed, and QA. Update documentation and configuration
examples. Keep all existing contracts unless a reviewed change is necessary.
Implement and test the acceptance conditions in DESIGN_FINDING.md,
including the real execution recheck and resident-worker policy.
Use distinct isolated fixtures for strict and shared modes. Retain
the entire existing regression suite. Never stop or signal external
processes; manage only explicitly registered dedicated units. Do not
treat process names, PID lists, memory size or sampled utilization as
proof of foreign process ownership or inactivity.

Run the full offline software gate, then the separately authorized
A16 desktop acceptance, using disposable storage and dedicated units
with existing local model weights. Record exact evidence, all limitations,
and any remaining defects. Do not change the existing Stable Sound or
ComfyUI service. Commit implementation and acceptance evidence separately.
