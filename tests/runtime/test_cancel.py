"""A05: cancellation before and during a GPU job, idempotent and isolated."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from tests.runtime.conftest import fake_plan, make_harness, noop_emit, wait_until


async def test_cancel_before_execute_never_loads(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan(fence="fence-early")
        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)
        assert excinfo.value.code == "CANCELLED"
        assert harness.adapter.load_calls == []
        assert harness.adapter.run_calls == []
        assert harness.unit.start_calls == 0
    finally:
        await harness.runtime.close()


async def test_cancel_during_loading_stops_the_unit(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.load_gate = asyncio.Event()
        plan = fake_plan(fence="fence-loading")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.load_calls))

        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault) as excinfo:
            await task
        assert excinfo.value.code == "CANCELLED"
        assert harness.adapter.run_calls == []
        assert harness.unit.stop_calls == [15.0]
        assert harness.unit.is_active() is False
    finally:
        await harness.runtime.close()


async def test_cancel_during_running_stops_the_unit(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_gate = asyncio.Event()
        plan = fake_plan(fence="fence-running")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.run_calls))

        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault) as excinfo:
            await task
        assert excinfo.value.code == "CANCELLED"
        assert harness.adapter.cancel_calls == [plan.fence]
        assert harness.unit.stop_calls == [15.0]
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_cancel_is_idempotent(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_gate = asyncio.Event()
        plan = fake_plan(fence="fence-twice")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.run_calls))

        await harness.runtime.cancel(plan.fence)
        await harness.runtime.cancel(plan.fence)
        await harness.runtime.cancel(plan.fence)

        with pytest.raises(RuntimeFault):
            await task
        assert harness.adapter.cancel_calls == [plan.fence]
        assert harness.unit.stop_calls == [15.0]
    finally:
        await harness.runtime.close()


async def test_stale_fence_cancel_does_not_touch_the_running_job(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        gate = asyncio.Event()
        harness.adapter.run_gate = gate
        plan = fake_plan(fence="fence-current")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.run_calls))

        await harness.runtime.cancel("fence-from-a-previous-run")

        assert harness.unit.stop_calls == []
        assert harness.adapter.cancel_calls == []
        assert not task.done()

        gate.set()
        await task
        assert harness.adapter.run_calls == [plan]
    finally:
        await harness.runtime.close()


async def test_cancel_after_finish_is_a_no_op(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan(fence="fence-done")
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        stops = len(harness.unit.stop_calls)

        await harness.runtime.cancel(plan.fence)

        assert len(harness.unit.stop_calls) == stops
        assert (await harness.status())["state"] == "RESIDENT_IDLE"
    finally:
        await harness.runtime.close()


async def test_cancel_stop_failure_quarantines(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_gate = asyncio.Event()
        harness.unit.stop_failures = 1
        plan = fake_plan(fence="fence-broken")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.run_calls))

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.cancel(plan.fence)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert (await harness.status())["state"] == "QUARANTINED"

        with pytest.raises(RuntimeFault):
            await task
    finally:
        await harness.runtime.close()
