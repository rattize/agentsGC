"""Runtime factory (wave 0 stub).

Owned by the Runtime role.  ``build_runtime`` is the frozen composition-root
entry point declared in ``docs/TASKS.md``:

    studio.runtime.build_runtime(
        settings: Mapping[str, object], adapters: Mapping[str, Adapter]
    ) -> Runtime

The wave 0 stub only supports ``GET /v1/gpu`` shaped status so the control plane
can boot before the real GPU ownership implementation lands.
"""

from __future__ import annotations

from collections.abc import Mapping

from studio.contracts.adapter import Adapter
from studio.contracts.runtime import Emit, Plan, Result, Runtime, RuntimeFault, WaitReason

__all__ = ["build_runtime"]


class _StubRuntime:
    def __init__(self, settings: Mapping[str, object]) -> None:
        self._settings = settings

    async def start(self) -> None:
        return None

    async def status(self) -> Mapping[str, object]:
        simulated = bool(self._settings.get("simulated", True))
        return {
            "state": "IDLE" if simulated else "OFFLINE",
            "simulated": simulated,
            "device_uuid": self._settings.get("device_uuid"),
            "total_mib": self._settings.get("total_mib"),
            "free_mib": self._settings.get("free_mib"),
            "temperature_c": self._settings.get("temperature_c"),
            "external_compute_count": 0 if simulated else None,
            "observed_at": None,
            "active_job_id": None,
            "reason": None,
        }

    async def admit(self, plan: Plan) -> WaitReason | None:
        return None

    async def execute(self, plan: Plan, emit: Emit) -> Result:
        raise RuntimeFault("INTERNAL", "Runtime is not implemented in this build")

    async def cancel(self, fence: str) -> None:
        return None

    async def finish(self, fence: str, keep_warm: bool) -> None:
        return None

    async def close(self) -> None:
        return None


def build_runtime(
    settings: Mapping[str, object], adapters: Mapping[str, Adapter]
) -> Runtime:
    return _StubRuntime(settings)
