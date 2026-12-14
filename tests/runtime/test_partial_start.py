"""CS-03: ownership from before ``unit.start()`` until a verified stop.

The fake unit can activate and then lose its acknowledgement, hang inside
``start`` or refuse to stop.  A partially started worker must never be forgotten:
the next GPU start stays refused until the reclaim is verified, and ``close()``
must stop it.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import (
    UNIT_NAME,
    fake_plan,
    make_harness,
    noop_emit,
    wait_until,
)


async def test_lost_start_acknowledgement_stops_and_verifies(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.start_fail_after_activation = True
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)

        assert excinfo.value.code == "WORKER_CRASH"
        assert unit.stop_calls == [15.0]
        assert unit.is_active() is False
        # The reclaim was verified, so the next GPU start is allowed again.
        assert await harness.runtime.admit(fake_plan()) is None

        await harness.runtime.execute(
            fake_plan(fence="fence-2", job_id="00000000-0000-4000-8000-000000000002"),
            noop_emit,
        )
        assert unit.start_calls == 2
    finally:
        await harness.runtime.close()


async def test_start_failure_without_activation_is_still_stopped(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.start_failures = 1
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)

        assert excinfo.value.code == "WORKER_CRASH"
        assert unit.stop_calls == [15.0]
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        await harness.runtime.close()


async def test_unverifiable_partial_start_quarantines_and_close_stops_it(
    tmp_path: Path,
) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.start_fail_after_activation = True
        unit.stay_active_after_stop = True
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)

        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert (await harness.status())["state"] == "QUARANTINED"
        starts = unit.start_calls
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
        assert unit.start_calls == starts

        # close() must still try to stop the partially started unit.
        assert len(unit.stop_calls) == 1
        await harness.runtime.close()
        assert len(unit.stop_calls) == 2
    finally:
        unit.clear()
        await harness.runtime.close()


async def test_cancelled_start_waits_then_stops_and_verifies(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.start_gate = threading.Event()
        unit.stop_seen_active.clear()  # drop the startup reclaim
        plan = fake_plan()
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(unit.start_entered.is_set)

        task.cancel()
        # The start call cannot be cancelled: let it finish, then the stop runs.
        unit.start_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

        assert unit.stop_calls == [15.0]
        assert unit.stop_seen_active == [True]
        assert unit.is_active() is False
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        unit.start_gate = None
        await harness.runtime.close()


async def test_shutdown_during_start_stops_the_unit(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.start_gate = threading.Event()
        load_gate = asyncio.Event()
        harness.adapter.load_gate = load_gate
        plan = fake_plan()
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(unit.start_entered.is_set)

        closing = asyncio.create_task(harness.runtime.close())
        unit.start_gate.set()
        await wait_until(lambda: bool(unit.stop_calls))
        load_gate.set()
        await asyncio.wait_for(closing, timeout=5)
        await asyncio.wait_for(task, timeout=5)

        assert unit.is_active() is False
        assert len(unit.stop_calls) >= 1
    finally:
        unit.start_gate = None
        await harness.runtime.close()


async def test_stop_requested_during_start_waits_for_the_start(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.stop_seen_active.clear()
        unit.start_gate = threading.Event()
        plan = fake_plan(fence="fence-slow-start")
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(unit.start_entered.is_set)

        cancelling = asyncio.create_task(harness.runtime.cancel(plan.fence))
        await asyncio.sleep(0)
        # The stop is waiting for the start: it has not been called yet.
        assert unit.stop_calls == []
        assert not cancelling.done()

        unit.start_gate.set()
        with pytest.raises(RuntimeFault) as excinfo:
            await asyncio.wait_for(task, timeout=5)
        assert excinfo.value.code == "CANCELLED"
        await asyncio.wait_for(cancelling, timeout=5)

        assert unit.stop_calls == [15.0]
        # The stop observed the completed start, never a half-started unit.
        assert unit.stop_seen_active == [True]
        assert unit.is_active() is False
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        unit.start_gate = None
        await harness.runtime.close()


async def test_restart_after_a_partial_start_reclaims_the_unit(tmp_path: Path) -> None:
    """A crash during start is reclaimed by the next start's reconciliation."""

    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    unit.start_fail_after_activation = True
    unit.stay_active_after_stop = True
    with pytest.raises(RuntimeFault):
        await harness.runtime.execute(fake_plan(), noop_emit)
    assert unit.is_active() is True

    # Simulate the process dying without closing: a new Runtime must reclaim it.
    unit.stay_active_after_stop = False
    unit.start_fail_after_activation = False
    unit.stop_calls.clear()
    harness.runtime._host_lock.release()  # type: ignore[union-attr]
    fresh = await make_harness(tmp_path, unit=unit).start()
    try:
        assert fresh.boot_stop_calls == [15.0]
        assert unit.is_active() is False
        assert (await fresh.status())["state"] == "IDLE"
        assert await fresh.runtime.admit(fake_plan()) is None
    finally:
        await fresh.runtime.close()
