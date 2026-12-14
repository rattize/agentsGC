"""Shared helpers for the Runtime tests.

Every test drives the real :class:`RuntimeService` with a fake clock, a fake
NVML observer, a fake managed unit and a fake adapter.  No GPU, no systemd, no
network and no sleep longer than a few milliseconds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path

from studio.core.clock import FakeClock
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = REPO_ROOT / "contracts"
UNIT_NAME = "creation-gpu-worker"


def runtime_settings(tmp_path: Path, **overrides: object) -> dict[str, object]:
    """Baseline ``runtime:`` mapping for the fake profile."""

    settings: dict[str, object] = {
        "mode": "fake",
        "device_uuid": "GPU-0000-0000-0000-0000",
        "lock_path": str(tmp_path / "gpu.lock"),
        "unit": UNIT_NAME,
        "idle_seconds": 60,
        "thermal_limit_c": 80,
        "thermal_release_c": 75,
        "stop_grace_seconds": 15,
        "recovery_grace_seconds": 0.04,
        "cancel_grace_seconds": 10,
        "warm_vram_headroom_mib": 1024,
        "sample_interval_seconds": 2,
        "total_mib": 24576,
        "free_mib": 24000,
        "temperature_c": 50,
    }
    settings.update(overrides)
    return settings


class Harness:
    """Bundle of the runtime and every fake it was built with."""

    def __init__(
        self,
        *,
        runtime: RuntimeService,
        clock: FakeClock,
        observer: FakeGpuObserver,
        unit: FakeUnitController,
        adapter: FakeAdapter,
        events: list[str],
    ) -> None:
        self.runtime = runtime
        self.clock = clock
        self.observer = observer
        self.unit = unit
        self.adapter = adapter
        self.events = events
        self.boot_stop_calls: list[float] = []
        self.boot_start_calls = 0
        self.boot_events: list[str] = []

    async def start(self) -> Harness:
        """Start the runtime and reset call records past the startup reclaim.

        The startup stop of every known unit is asserted separately through
        ``boot_stop_calls``; other tests want the counters of their own actions.
        """

        await self.runtime.start()
        self.boot_stop_calls = list(self.unit.stop_calls)
        self.boot_start_calls = self.unit.start_calls
        self.boot_events = list(self.events)
        self.unit.stop_calls.clear()
        self.unit.start_calls = 0
        self.events.clear()
        return self

    async def tick(self) -> None:
        await self.runtime.tick()

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    async def status(self) -> Mapping[str, object]:
        return await self.runtime.status()


async def noop_emit(progress) -> None:  # noqa: ANN001 - contract type
    return None


def make_harness(
    tmp_path: Path,
    *,
    observer: FakeGpuObserver | None = None,
    unit: FakeUnitController | None = None,
    adapter: FakeAdapter | None = None,
    clock: FakeClock | None = None,
    events: list[str] | None = None,
    adapters: Mapping[str, object] | None = None,
    auto_monitor: bool = False,
    **settings_overrides: object,
) -> Harness:
    settings = runtime_settings(tmp_path, **settings_overrides)
    clock = clock or FakeClock()
    observer = observer or FakeGpuObserver(total_mib=24576, free_mib=24000, temperature_c=50)
    events = [] if events is None else events
    unit = unit or FakeUnitController(UNIT_NAME, events=events)
    adapter = adapter or FakeAdapter("mock", events=events)
    mapping = adapters if adapters is not None else {"mock": adapter}
    runtime = RuntimeService(
        settings,
        mapping,  # type: ignore[arg-type]
        clock=clock,
        observer=observer,
        units=unit,
        auto_monitor=auto_monitor,
    )
    return Harness(
        runtime=runtime,
        clock=clock,
        observer=observer,
        unit=unit,
        adapter=adapter,
        events=events,
    )


async def wait_until(predicate, *, limit: int = 250, interval: float = 0.002) -> None:
    """Yield to the event loop until ``predicate`` is true.

    ``interval`` is a couple of milliseconds so a thread hop (``to_thread`` for
    the unit controller) can complete; the whole helper stays far below any
    acceptance-test timing assumption.
    """

    for _ in range(limit):
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition was not reached")


__all__ = [
    "CONTRACTS",
    "Harness",
    "REPO_ROOT",
    "UNIT_NAME",
    "fake_plan",
    "make_harness",
    "noop_emit",
    "runtime_settings",
    "wait_until",
]
