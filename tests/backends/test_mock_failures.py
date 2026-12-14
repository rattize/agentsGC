"""A07/A08: mock failure injection, cancellation and load accounting."""

from __future__ import annotations

import asyncio

import pytest

from studio.contracts.runtime import Progress, RuntimeFault
from tests.backends.conftest import build_mock, make_plan, run_plan


@pytest.mark.parametrize(
    ("simulate", "code"),
    [
        ("failure", "UPSTREAM_ERROR"),
        ("crash", "WORKER_CRASH"),
        ("oom", "GPU_OOM"),
    ],
)
async def test_failure_modes_raise_mapped_faults(tmp_path, simulate: str, code: str) -> None:
    adapter = build_mock()
    plan = make_plan(
        tmp_path,
        model_id="mock-image",
        parameters={"prompt": "fail", "seed": 1, "simulate": simulate},
    )
    with pytest.raises(RuntimeFault) as caught:
        await run_plan(adapter, plan)
    assert caught.value.code == code
    assert caught.value.public_message


async def test_stall_blocks_until_cancelled(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(
        tmp_path,
        model_id="mock-audio",
        parameters={"prompt": "stall", "seed": 1, "simulate": "stall"},
    )
    started = asyncio.Event()
    progress: list[Progress] = []

    async def emit(item: Progress) -> None:
        progress.append(item)
        started.set()

    task = asyncio.create_task(adapter.run(plan, emit))
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0.01)
    assert not task.done()

    await adapter.cancel(plan.fence)
    with pytest.raises(RuntimeFault) as caught:
        await asyncio.wait_for(task, timeout=1)
    assert caught.value.code == "CANCELLED"
    assert len(progress) >= 2


async def test_cancel_before_start_prevents_run(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path)
    await adapter.cancel(plan.fence)
    with pytest.raises(RuntimeFault) as caught:
        await run_plan(adapter, plan)
    assert caught.value.code == "CANCELLED"


async def test_cancel_after_start_interrupts_run(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path)

    async def emit(_: Progress) -> None:
        await adapter.cancel(plan.fence)

    with pytest.raises(RuntimeFault) as caught:
        await adapter.run(plan, emit)
    assert caught.value.code == "CANCELLED"


async def test_cancel_is_idempotent(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path)
    await adapter.cancel(plan.fence)
    await adapter.cancel(plan.fence)
    with pytest.raises(RuntimeFault) as caught:
        await run_plan(adapter, plan)
    assert caught.value.code == "CANCELLED"


async def test_load_is_counted_once_per_reuse_key(tmp_path) -> None:
    adapter = build_mock()
    first = make_plan(tmp_path, reuse_key="model:1:cpu", job_id="job-1", fence="fence-1")
    second = make_plan(tmp_path, reuse_key="model:1:cpu", job_id="job-2", fence="fence-2")
    other = make_plan(tmp_path, reuse_key="model:2:cpu", job_id="job-3", fence="fence-3")

    await adapter.load(first)
    await adapter.load(second)
    assert adapter.load_counts["model:1:cpu"] == 1

    await adapter.load(other)
    assert adapter.load_counts["model:2:cpu"] == 1
    assert adapter.loaded_keys == frozenset({"model:1:cpu", "model:2:cpu"})


async def test_unload_resets_loaded_keys(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, reuse_key="model:1:cpu")
    await adapter.load(plan)
    assert adapter.loaded_keys == frozenset({"model:1:cpu"})

    await adapter.unload()
    assert adapter.loaded_keys == frozenset()
    await adapter.load(plan)
    assert adapter.load_counts["model:1:cpu"] == 2


async def test_health_is_ok(tmp_path) -> None:
    adapter = build_mock()
    assert await adapter.health() == "ok"


async def test_successful_progress_is_deterministic(tmp_path) -> None:
    adapter = build_mock()
    first = make_plan(
        tmp_path,
        model_id="mock-mesh",
        job_id="job-a",
        fence="fence-a",
        staging=tmp_path / "a",
    )
    second = make_plan(
        tmp_path,
        model_id="mock-mesh",
        job_id="job-b",
        fence="fence-b",
        staging=tmp_path / "b",
    )

    _, progress_a = await run_plan(adapter, first)
    _, progress_b = await run_plan(adapter, second)
    assert len(progress_a) >= 2
    assert all(item.phase == "RUNNING" for item in progress_a)
    assert [(item.phase, item.stage, item.percent) for item in progress_a] == [
        (item.phase, item.stage, item.percent) for item in progress_b
    ]
    assert [item.percent for item in progress_a] == [10.0, 55.0, 90.0]


@pytest.mark.parametrize(
    "parameters",
    [
        {"seed": 1},
        {"prompt": "", "seed": 1},
        {"prompt": "x", "seed": -1},
        {"prompt": "x", "seed": 4294967296},
        {"prompt": "x", "seed": 1, "simulate": "explode"},
    ],
)
async def test_invalid_parameters_are_rejected(tmp_path, parameters: dict[str, object]) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, parameters=parameters)
    with pytest.raises(RuntimeFault) as caught:
        await run_plan(adapter, plan)
    assert caught.value.code == "INVALID_INPUT"


async def test_unknown_model_is_unavailable(tmp_path) -> None:
    adapter = build_mock()
    plan = make_plan(tmp_path, model_id="mock-unknown")
    with pytest.raises(RuntimeFault) as caught:
        await run_plan(adapter, plan)
    assert caught.value.code == "MODEL_UNAVAILABLE"


async def test_undeclared_model_is_unavailable(tmp_path) -> None:
    adapter = build_mock(models=["mock-image"])
    plan = make_plan(tmp_path, model_id="mock-audio")
    with pytest.raises(RuntimeFault) as caught:
        await run_plan(adapter, plan)
    assert caught.value.code == "MODEL_UNAVAILABLE"
