"""CS-17: an isolated fixture worker proves the process boundary and crash path.

The worker runs in its own OS process and speaks newline-delimited JSON with a
64 KiB line cap.  The supervisor only signals the child it started, maps an
unexpected exit to ``WORKER_CRASH`` and distinguishes a cooperative stop from a
forced kill.
"""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.core.clock import FakeClock
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import make_harness, noop_emit, wait_until
from tests.runtime.fixture_worker import (
    FixtureWorkerSupervisor,
    WorkerCrash,
    WorkerProtocolError,
    pid_exists,
)


async def test_worker_speaks_start_progress_and_result() -> None:
    supervisor = FixtureWorkerSupervisor(mode="ok", fence="fence-ok")
    try:
        messages = await supervisor.run()
    finally:
        await supervisor.close()

    assert [message["type"] for message in messages] == ["start", "progress", "result"]
    assert all(message["fence"] == "fence-ok" for message in messages)
    assert messages[0]["pid"] == supervisor.pid


async def test_worker_reports_a_structured_error() -> None:
    supervisor = FixtureWorkerSupervisor(mode="error", fence="fence-error")
    try:
        messages = await supervisor.run()
    finally:
        await supervisor.close()

    assert messages[-1] == {
        "type": "error",
        "fence": "fence-error",
        "code": "UPSTREAM_ERROR",
    }


async def test_unexpected_exit_maps_to_worker_crash() -> None:
    supervisor = FixtureWorkerSupervisor(mode="crash", fence="fence-crash")
    try:
        with pytest.raises(WorkerCrash) as excinfo:
            await supervisor.run()
        assert excinfo.value.code == "WORKER_CRASH"
        assert excinfo.value.returncode == 1
    finally:
        await supervisor.close()


async def test_signal_death_maps_to_worker_crash() -> None:
    supervisor = FixtureWorkerSupervisor(mode="segfault", fence="fence-segv")
    try:
        with pytest.raises(WorkerCrash) as excinfo:
            await supervisor.run()
        assert excinfo.value.code == "WORKER_CRASH"
        assert excinfo.value.returncode == -signal.SIGSEGV
    finally:
        await supervisor.close()


async def test_cooperative_stop_is_confirmed() -> None:
    supervisor = FixtureWorkerSupervisor(mode="hang", fence="fence-term", grace=2.0)
    await supervisor.start()
    try:
        result = await supervisor.stop()
    finally:
        await supervisor.close()

    assert result.outcome == "terminated"
    assert result.confirmed is True
    assert not pid_exists(supervisor.pid)


async def test_non_cooperative_stop_is_killed_within_the_bound() -> None:
    supervisor = FixtureWorkerSupervisor(
        mode="ignore-term", fence="fence-kill", grace=0.3
    )
    await supervisor.start()
    pid = supervisor.pid
    try:
        result = await supervisor.stop()
    finally:
        await supervisor.close()

    # A non-cooperative task is *terminated by force*, never a clean stop.
    assert result.outcome == "killed"
    assert result.confirmed is False
    assert result.returncode == -signal.SIGKILL
    assert not pid_exists(pid)


async def test_oversized_line_is_rejected() -> None:
    supervisor = FixtureWorkerSupervisor(mode="oversized", fence="fence-big")
    await supervisor.spawn()
    try:
        with pytest.raises(WorkerProtocolError):
            await supervisor.read()
    finally:
        await supervisor.close()

    assert supervisor.process is not None
    assert supervisor.process.returncode is not None


async def test_worker_stderr_does_not_corrupt_the_protocol() -> None:
    supervisor = FixtureWorkerSupervisor(mode="noisy", fence="fence-noisy")
    try:
        messages = await supervisor.run()
    finally:
        await supervisor.close()

    assert [message["type"] for message in messages] == ["start", "progress", "result"]


async def test_parent_shutdown_leaves_no_orphan() -> None:
    supervisor = FixtureWorkerSupervisor(mode="hang", fence="fence-orphan", grace=2.0)
    await supervisor.start()
    pid = supervisor.pid
    assert pid_exists(pid)

    await supervisor.close()

    assert not pid_exists(pid)
    assert supervisor.process is not None
    assert supervisor.process.returncode is not None


async def test_unrelated_child_pid_is_never_signalled() -> None:
    unrelated = await asyncio.create_subprocess_exec(
        "sleep",
        "30",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    supervisor = FixtureWorkerSupervisor(mode="ignore-term", fence="fence-neighbour", grace=0.2)
    await supervisor.start()
    try:
        result = await supervisor.stop()
        assert result.outcome == "killed"
        assert unrelated.returncode is None
        assert pid_exists(unrelated.pid)
    finally:
        await supervisor.close()
        if unrelated.returncode is None:
            unrelated.kill()
        await unrelated.wait()


async def test_cpu_parallel_jobs_are_unaffected_by_a_crashing_worker(
    tmp_path: Path,
) -> None:
    adapter = FakeAdapter("mock")
    gate = asyncio.Event()
    adapter.run_gate = gate
    unit = FakeUnitController("creation-gpu-worker")
    runtime = RuntimeService(
        {
            "mode": "fake",
            "device_uuid": "GPU-fixture",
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
    boot_stops = list(unit.stop_calls)  # the startup reclaim only
    supervisor = FixtureWorkerSupervisor(mode="segfault", fence="fence-cpu")
    try:
        first = asyncio.create_task(
            runtime.execute(fake_plan(lane="cpu", fence="cpu-1"), noop_emit)
        )
        second = asyncio.create_task(
            runtime.execute(
                fake_plan(
                    lane="cpu",
                    fence="cpu-2",
                    job_id="00000000-0000-4000-8000-000000000002",
                ),
                noop_emit,
            )
        )
        await wait_until(lambda: len(adapter.run_calls) == 2)

        with pytest.raises(WorkerCrash):
            await supervisor.run()

        gate.set()
        await asyncio.gather(first, second)

        assert adapter.max_active == 2
        assert unit.start_calls == 0
        assert unit.stop_calls == boot_stops
    finally:
        gate.set()
        await supervisor.close()
        await runtime.close()


async def test_non_cooperative_cpu_task_is_not_a_clean_cancel(
    tmp_path: Path, monkeypatch
) -> None:
    """CS-17: a CPU task that ignores cancellation is not reported as stopped."""

    from studio.runtime import runtime as runtime_module

    monkeypatch.setattr(runtime_module, "ABANDON_TIMEOUT_SECONDS", 0.02)
    adapter = StubbornAdapter()
    harness = await make_harness(tmp_path, adapter=adapter).start()
    try:
        plan = fake_plan(lane="cpu", fence="cpu-stubborn")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: adapter.worker is not None)

        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault) as excinfo:
            await task
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert adapter.cancellations >= 1
        assert adapter.worker is not None and not adapter.worker.done()
    finally:
        adapter.release.set()
        if adapter.worker is not None:
            adapter.worker.cancel()
            await asyncio.gather(adapter.worker, return_exceptions=True)
        await harness.runtime.close()


async def test_cooperative_cpu_task_is_a_confirmed_cancel(tmp_path: Path) -> None:
    adapter = FakeAdapter("mock")
    gate = asyncio.Event()
    adapter.run_gate = gate
    harness = await make_harness(tmp_path, adapter=adapter).start()
    try:
        plan = fake_plan(lane="cpu", fence="cpu-cooperative")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(adapter.run_calls))

        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault) as excinfo:
            await task
        assert excinfo.value.code == "CANCELLED"
    finally:
        gate.set()
        await harness.runtime.close()


class StubbornAdapter(FakeAdapter):
    """A CPU task that suppresses cancellation until the test releases it."""

    def __init__(self) -> None:
        super().__init__("mock")
        self.release = asyncio.Event()
        self.cancellations = 0
        self.worker: asyncio.Task[object] | None = None

    async def run(self, plan, emit):
        self.run_calls.append(plan)
        self.worker = asyncio.current_task()
        while True:
            try:
                await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                self.cancellations += 1
                if self.release.is_set():
                    raise
                continue


def test_fixture_worker_is_not_a_production_module() -> None:
    import studio.runtime

    assert not hasattr(studio.runtime, "fixture_worker")
    assert os.path.basename(__file__) == "test_fixture_worker.py"
