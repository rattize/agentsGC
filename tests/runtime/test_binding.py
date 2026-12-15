"""CS-04: every backend/profile is bound to one dedicated unit, device, endpoint.

Two fake units and two adapters prove the routing: a plan is started, stopped,
cancelled and reclaimed only through the unit bound to its ``backend_id``, and an
unrelated unit is never touched.  Ambiguous or unknown bindings refuse ``start``
so Core keeps CPU work in degraded mode.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.core.clock import FakeClock
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import noop_emit, wait_until


class TaggedUnit(FakeUnitController):
    """Fake unit that also records a shared, ordered timeline."""

    def __init__(self, name: str, tag: str, timeline: list[str]) -> None:
        super().__init__(name)
        self.tag = tag
        self.timeline = timeline

    def start(self) -> None:
        self.timeline.append(f"{self.tag}:start")
        super().start()

    def stop(self, grace_seconds: float) -> None:
        self.timeline.append(f"{self.tag}:stop")
        super().stop(grace_seconds)


def two_backend_settings(tmp_path: Path, **overrides: object) -> dict[str, object]:
    # One Studio owns one GPU: the global identity and every GPU binding name
    # the same device (S03).  Two backends still prove per-backend unit routing.
    settings: dict[str, object] = {
        "mode": "fake",
        "device_uuid": "GPU-fixture",
        "lock_path": str(tmp_path / "gpu.lock"),
        "units": {"mock": "worker-mock", "stable-audio": "worker-audio"},
        "backends": {
            "mock": {
                "device_uuid": "GPU-fixture",
                "endpoint": "http://127.0.0.1:8765",
            },
            "stable-audio": {
                "device_uuid": "GPU-fixture",
                "endpoint": "http://127.0.0.1:8766",
            },
        },
        "idle_seconds": 60,
        "thermal_limit_c": 80,
        "thermal_release_c": 75,
        "stop_grace_seconds": 15,
        "recovery_grace_seconds": 0.04,
        "total_mib": 24576,
        "free_mib": 24000,
        "temperature_c": 50,
    }
    settings.update(overrides)
    return settings


class TwoBackend:
    def __init__(self, tmp_path: Path, *, settings: dict[str, object] | None = None) -> None:
        self.timeline: list[str] = []
        self.mock_unit = TaggedUnit("worker-mock", "mock", self.timeline)
        self.audio_unit = TaggedUnit("worker-audio", "audio", self.timeline)
        self.mock_adapter = FakeAdapter("mock")
        self.audio_adapter = FakeAdapter("stable-audio")
        self.clock = FakeClock()
        self.observer = FakeGpuObserver(total_mib=24576, free_mib=24000, temperature_c=50)
        self.runtime = RuntimeService(
            settings or two_backend_settings(tmp_path),
            {"mock": self.mock_adapter, "stable-audio": self.audio_adapter},
            clock=self.clock,
            observer=self.observer,
            units={
                "worker-mock": self.mock_unit,
                "worker-audio": self.audio_unit,
            },
            auto_monitor=False,
        )

    async def start(self) -> TwoBackend:
        await self.runtime.start()
        self.timeline.clear()
        for unit in (self.mock_unit, self.audio_unit):
            unit.stop_calls.clear()
            unit.start_calls = 0
        return self

    async def close(self) -> None:
        await self.runtime.close()


def mock_plan(**kwargs: object):
    return fake_plan(backend_id="mock", reuse_key="mock:image:1:fp32", **kwargs)


def audio_plan(**kwargs: object):
    return fake_plan(
        backend_id="stable-audio",
        model_id="stable-audio-3",
        reuse_key="stable-audio:medium:3:fp32",
        **kwargs,
    )


async def test_each_plan_uses_only_its_bound_unit(tmp_path: Path) -> None:
    harness = await TwoBackend(tmp_path).start()
    try:
        await harness.runtime.execute(mock_plan(), noop_emit)
        await harness.runtime.finish("fence-0001", keep_warm=False)

        assert harness.mock_unit.start_calls == 1
        assert harness.mock_unit.stop_calls == [15.0]
        assert harness.audio_unit.start_calls == 0
        assert harness.audio_unit.stop_calls == []

        await harness.runtime.execute(
            audio_plan(fence="audio-fence", job_id="00000000-0000-4000-8000-0000000000a1"),
            noop_emit,
        )
        await harness.runtime.finish("audio-fence", keep_warm=False)

        assert harness.audio_unit.start_calls == 1
        assert harness.audio_unit.stop_calls == [15.0]
        assert harness.mock_unit.start_calls == 1
        assert harness.mock_unit.stop_calls == [15.0]
        assert harness.timeline == [
            "mock:start",
            "mock:stop",
            "audio:start",
            "audio:stop",
        ]
    finally:
        await harness.close()


async def test_profile_switch_reclaims_the_old_unit_before_the_new_load(
    tmp_path: Path,
) -> None:
    harness = await TwoBackend(tmp_path).start()
    try:
        await harness.runtime.execute(mock_plan(), noop_emit)
        await harness.runtime.finish("fence-0001", keep_warm=True)

        await harness.runtime.execute(
            audio_plan(fence="audio-fence", job_id="00000000-0000-4000-8000-0000000000a1"),
            noop_emit,
        )

        assert harness.timeline == ["mock:start", "mock:stop", "audio:start"]
        assert harness.mock_unit.is_active() is False
        assert harness.audio_unit.is_active() is True
    finally:
        await harness.close()


async def test_cancel_cleans_up_only_the_bound_unit(tmp_path: Path) -> None:
    harness = await TwoBackend(tmp_path).start()
    try:
        harness.audio_adapter.run_gate = asyncio.Event()
        plan = audio_plan(
            fence="audio-cancel", job_id="00000000-0000-4000-8000-0000000000a2"
        )
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.audio_adapter.run_calls))

        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault) as excinfo:
            await task
        assert excinfo.value.code == "CANCELLED"
        assert harness.audio_unit.stop_calls == [15.0]
        assert harness.audio_unit.is_active() is False
        assert harness.mock_unit.start_calls == 0
        assert harness.mock_unit.stop_calls == []
    finally:
        await harness.close()


async def test_unknown_fence_cleanup_targets_the_worker_unit(tmp_path: Path) -> None:
    """A failed audio job is reclaimed on the audio unit, never the mock one."""

    harness = await TwoBackend(tmp_path).start()
    try:
        harness.audio_adapter.run_error = RuntimeError("worker died")
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(
                audio_plan(
                    fence="audio-crash", job_id="00000000-0000-4000-8000-0000000000a3"
                ),
                noop_emit,
            )
        assert excinfo.value.code == "WORKER_CRASH"
        assert harness.audio_unit.stop_calls == [15.0]
        assert harness.mock_unit.stop_calls == []
        assert harness.mock_unit.start_calls == 0
    finally:
        await harness.close()


async def test_bindings_are_reported_for_diagnostics(tmp_path: Path) -> None:
    harness = await TwoBackend(tmp_path).start()
    try:
        assert harness.runtime.unit_bindings == {
            "mock": ("worker-mock", "GPU-fixture", "http://127.0.0.1:8765"),
            "stable-audio": ("worker-audio", "GPU-fixture", "http://127.0.0.1:8766"),
        }
    finally:
        await harness.close()


async def _refused_start(tmp_path: Path, settings: dict[str, object]) -> RuntimeFault:
    harness = TwoBackend(tmp_path, settings=settings)
    with pytest.raises(RuntimeFault) as excinfo:
        await harness.runtime.start()
    assert excinfo.value.code == "INTERNAL"
    assert excinfo.value.public_message == "Runtime configuration is invalid"
    # A refused configuration starts, stops and reclaims nothing.
    assert harness.mock_unit.start_calls == 0
    assert harness.mock_unit.stop_calls == []
    assert harness.audio_unit.start_calls == 0
    assert harness.audio_unit.stop_calls == []
    return excinfo.value


async def test_shared_unit_between_two_backends_is_refused(tmp_path: Path) -> None:
    settings = two_backend_settings(
        tmp_path, units={"mock": "worker", "stable-audio": "worker"}
    )
    await _refused_start(tmp_path, settings)


async def test_missing_binding_for_an_enabled_backend_is_refused(tmp_path: Path) -> None:
    settings = two_backend_settings(tmp_path)
    settings["units"] = {"mock": "worker-mock"}
    settings["backends"] = {"mock": {"device_uuid": "GPU-mock"}}
    await _refused_start(tmp_path, settings)


async def test_unregistered_unit_is_refused(tmp_path: Path) -> None:
    settings = two_backend_settings(tmp_path)
    settings["backends"] = {
        "mock": {"unit": "creation-gpu-worker.service", "device_uuid": "GPU-mock"},
        "stable-audio": {"device_uuid": "GPU-audio"},
    }
    await _refused_start(tmp_path, settings)


async def test_non_loopback_endpoint_is_refused(tmp_path: Path) -> None:
    settings = two_backend_settings(tmp_path)
    settings["backends"] = {
        "mock": {"device_uuid": "GPU-mock", "endpoint": "http://10.0.0.5:8765"},
        "stable-audio": {"device_uuid": "GPU-audio"},
    }
    await _refused_start(tmp_path, settings)


async def test_nvml_requires_a_device_uuid_per_binding(tmp_path: Path) -> None:
    settings = two_backend_settings(tmp_path, mode="nvml", device_uuid=None)
    settings["backends"] = {
        "mock": {"endpoint": "http://127.0.0.1:8765"},
        "stable-audio": {"device_uuid": "GPU-audio"},
    }
    await _refused_start(tmp_path, settings)


async def test_device_identity_mismatch_refuses_start_without_any_unit_action(
    tmp_path: Path,
) -> None:
    """The observer's global UUID and the binding's UUID must be the same GPU."""

    settings = two_backend_settings(tmp_path)
    settings["device_uuid"] = "GPU-observed"
    settings["backends"]["mock"]["device_uuid"] = "GPU-bound"
    await _refused_start(tmp_path, settings)

    # Admission and execution under the same identity are refused too, so a
    # mismatched profile can never start the worker of another GPU.
    harness = TwoBackend(tmp_path, settings=settings)
    with pytest.raises(RuntimeFault) as excinfo:
        await harness.runtime.admit(mock_plan())
    assert excinfo.value.code == "INTERNAL"
    assert harness.mock_unit.start_calls == 0
    assert harness.mock_unit.stop_calls == []


async def test_missing_global_device_uuid_with_a_bound_gpu_is_refused(
    tmp_path: Path,
) -> None:
    settings = two_backend_settings(tmp_path, device_uuid=None)
    settings["backends"] = {
        "mock": {"endpoint": "http://127.0.0.1:8765"},
        "stable-audio": {"endpoint": "http://127.0.0.1:8766"},
    }
    await _refused_start(tmp_path, settings)


async def test_one_matching_device_identity_starts_and_is_reported(
    tmp_path: Path,
) -> None:
    harness = await TwoBackend(tmp_path).start()
    try:
        status = await harness.runtime.status()
        assert status["device_uuid"] == "GPU-fixture"
        assert {
            device for _, device, _ in harness.runtime.unit_bindings.values()
        } == {"GPU-fixture"}

        await harness.runtime.execute(mock_plan(), noop_emit)
        assert harness.mock_unit.start_calls == 1
        assert harness.audio_unit.start_calls == 0
    finally:
        await harness.close()


async def test_gpu_plan_for_a_cpu_only_backend_is_refused(tmp_path: Path) -> None:
    settings = two_backend_settings(tmp_path)
    settings["backends"]["mock"] = {"lane": "cpu"}
    harness = TwoBackend(tmp_path, settings=settings)
    await harness.runtime.start()
    try:
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(mock_plan(), noop_emit)
        assert excinfo.value.code == "INTERNAL"
        assert harness.mock_unit.start_calls == 0
    finally:
        await harness.close()


async def test_cpu_lane_adapter_needs_no_gpu_binding(tmp_path: Path) -> None:
    """A mock/CPU backend beside a GPU backend shares the process."""

    class LaneAdapter(FakeAdapter):
        def __init__(self, name: str, lane: str) -> None:
            super().__init__(name)
            self.lane = lane

        def describe(self):
            return ({"id": "model", "resources": {"lane": self.lane}},)

    settings = two_backend_settings(tmp_path)
    settings["units"] = {"stable-audio": "worker-audio"}
    settings["backends"] = {
        "stable-audio": {
            "device_uuid": "GPU-fixture",
            "endpoint": "http://127.0.0.1:8766",
        }
    }
    mock_unit = TaggedUnit("worker-mock", "mock", [])
    audio_unit = TaggedUnit("worker-audio", "audio", [])
    runtime = RuntimeService(
        settings,
        {
            "mock": LaneAdapter("mock", "cpu"),
            "stable-audio": LaneAdapter("stable-audio", "gpu"),
        },
        clock=FakeClock(),
        observer=FakeGpuObserver(),
        units={"worker-audio": audio_unit},
        auto_monitor=False,
    )
    await runtime.start()
    try:
        assert set(runtime.unit_bindings) == {"stable-audio"}
        await runtime.execute(
            fake_plan(backend_id="mock", lane="cpu", peak_vram_mib=None), noop_emit
        )
        await runtime.finish("fence-0001", keep_warm=False)
        assert mock_unit.start_calls == 0
        assert audio_unit.start_calls == 0
    finally:
        await runtime.close()


async def test_configured_profile_without_a_unit_key_binds_the_fake(tmp_path: Path) -> None:
    """The bundled mock profile sets no ``unit``; the fake is still releasable."""

    unit = FakeUnitController()  # its own name differs from the internal key
    runtime = RuntimeService(
        {
            "mode": "fake",
            "device_uuid": "fake-gpu-0000",
            "lock_path": str(tmp_path / "gpu.lock"),
            "recovery_grace_seconds": 0.04,
            "total_mib": 24576,
            "free_mib": 24000,
            "temperature_c": 50,
        },
        {"mock": FakeAdapter("mock")},
        clock=FakeClock(),
        observer=FakeGpuObserver(),
        units=unit,
        auto_monitor=False,
    )
    await runtime.start()
    unit.stop_calls.clear()  # the startup reclaim only
    try:
        await runtime.execute(fake_plan(), noop_emit)
        await runtime.finish("fence-0001", keep_warm=False)

        assert unit.stop_calls == [15.0]
        assert unit.is_active() is False
        assert (await runtime.status())["state"] == "IDLE"
    finally:
        await runtime.close()


async def test_single_unit_profile_still_binds_one_backend(tmp_path: Path) -> None:
    """A one-adapter, one-unit profile keeps working without an explicit map."""

    unit = FakeUnitController("creation-gpu-worker")
    adapter = FakeAdapter("mock")
    runtime = RuntimeService(
        {
            "mode": "fake",
            "device_uuid": "GPU-only",
            "lock_path": str(tmp_path / "gpu.lock"),
            "unit": "creation-gpu-worker",
            "recovery_grace_seconds": 0.04,
            "total_mib": 24576,
            "free_mib": 24000,
            "temperature_c": 50,
        },
        {"mock": adapter},
        clock=FakeClock(),
        observer=FakeGpuObserver(),
        units=unit,
        auto_monitor=False,
    )
    await runtime.start()
    try:
        assert runtime.unit_bindings == {"mock": ("creation-gpu-worker", "GPU-only", None)}
        await runtime.execute(mock_plan(), noop_emit)
        assert unit.start_calls == 1
    finally:
        await runtime.close()
