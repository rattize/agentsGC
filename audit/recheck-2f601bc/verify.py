"""Independent, bounded diagnostics for 2f601bc. Uses only temporary fixtures."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from studio.api.fixtures import png_checkerboard
from studio.app import create_app
from studio.core.config import LimitsSettings
from studio.runtime.fake import FakeAdapter
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController, UnitError
from studio.storage import objects
from studio.storage.objects import ObjectStore
from tests.integration.recheck_support import (
    AUDIO_MODEL,
    AudioUpstream,
    _audio_config,
    audio_stack,
    build_png,
    count_adapter_calls,
    gpu_stack,
    png_chunk,
)
from tests.integration.support import (
    OPERATOR,
    base_config,
    import_asset,
    submit_ok,
    wait_terminal,
    write_config,
)
from tests.runtime.conftest import fake_plan, make_harness, noop_emit


def submit_audio(api, key: str, duration: float):
    response = api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": "Local fixture", "duration": duration},
        },
    )
    assert response.status_code == 202, response.status_code
    return response.json()


def delayed_readiness(root: Path) -> None:
    with audio_stack(root) as stack:
        client = stack.adapter.client
        assert client is not None
        transport = client._transport
        original = transport.handler
        refusals = 0

        def handler(request):
            nonlocal refusals
            if stack.unit.is_active() and request.url.path == "/health" and refusals == 0:
                refusals += 1
                raise httpx.ConnectError("fixture listener is still starting", request=request)
            return original(request)

        transport.handler = handler
        accepted = submit_audio(stack.api, "audit-delayed-audio-v3", 1)
        finished = wait_terminal(stack.api, OPERATOR, accepted["id"])
        print(
            "cold listener initially unavailable:",
            f"state={finished['state']} code={(finished['error'] or {}).get('code')}",
            f"starts={stack.unit.start_calls} first-probe refusals={refusals}",
            f"generate calls={stack.upstream.paths.count('/audio/generate')}",
        )


def actual_catalogue_schema(root: Path) -> None:
    with audio_stack(root, idle_seconds=60) as stack:
        app_path = f"/v1/models/{AUDIO_MODEL}/1"

        def read_limit():
            document = stack.api.get(app_path, headers=OPERATOR).raise_for_status().json()
            return document["input_schema"]["properties"]["duration"]["maximum"]

        before = read_limit()
        accepted = submit_audio(stack.api, "audit-cold-schema-v3", 1)
        finished = wait_terminal(stack.api, OPERATOR, accepted["id"])
        assert finished["state"] == "SUCCEEDED"
        after = read_limit()
        local = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]["maximum"]
        oversized = submit_audio(stack.api, "audit-stale-schema-v3", 4)
        oversized_final = wait_terminal(stack.api, OPERATOR, oversized["id"])
        duration_sent = [
            json.loads(request.content)["duration"]
            for request in stack.upstream.requests
            if request.url.path == "/audio/generate"
        ][-1]
        stack.api.get("/v1/backends", headers=OPERATOR).raise_for_status()
        print(
            "duration after first successful generation:",
            f"REST before/after={before}/{after}, adapter={local},",
            f"duration 4 accepted as {oversized_final['state']}, upstream duration={duration_sent},",
            f"REST after backend GET={read_limit()}",
        )


def rejected_endpoint_still_probed(root: Path) -> None:
    """The entire HTTP transport is replaced before entering the app lifespan."""
    from tests.integration.recheck_support import AUDIO_TOKEN

    config = _audio_config(root, token=AUDIO_TOKEN, binding=None, idle_seconds=60)
    endpoint = "http://fixture-not-loopback.invalid:9"
    effective = config["profiles"]["mock"]
    effective["runtime"]["backends"][AUDIO_MODEL]["endpoint"] = endpoint
    effective["backends"][AUDIO_MODEL]["base_url"] = endpoint
    app = create_app(
        data_dir=root / "data",
        config_path=write_config(root / "studio.yaml", config),
        profile="mock",
    )
    container = app.state.container
    adapter = container.adapters[AUDIO_MODEL]
    asyncio.run(adapter.aclose())
    upstream = AudioUpstream()
    adapter._client = httpx.AsyncClient(
        base_url=endpoint, transport=httpx.MockTransport(upstream), trust_env=False
    )
    try:
        with TestClient(app) as client:
            model = client.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
            print(
                "non-loopback binding rejected by runtime:",
                f"degraded={container.runtime_degraded} health calls={len(upstream.requests)},",
                f"authenticated={all('authorization' in req.headers for req in upstream.requests)},",
                f"catalog={model.raise_for_status().json()['availability']}",
            )
    finally:
        asyncio.run(adapter.aclose())


async def mismatched_device(root: Path) -> None:
    observer_devices = []
    unit = FakeUnitController("audit-fixture.service")

    def observer(uuid):
        observer_devices.append(uuid)
        return FakeGpuObserver(free_mib=24000, temperature_c=50)

    settings = {
        "mode": "nvml",
        "device_uuid": "GPU-observed-fixture",
        "lock_path": str(root / "fixture.lock"),
        "units": {"mock": unit.name},
        "backends": {"mock": {"device_uuid": "GPU-bound-fixture", "unit": unit.name}},
        "recovery_grace_seconds": 0.04,
    }
    with patch("studio.runtime.runtime.NvidiaSmiObserver", side_effect=observer):
        runtime = RuntimeService(
            settings, {"mock": FakeAdapter("mock")}, units={unit.name: unit}, auto_monitor=False
        )
        await runtime.start()
        try:
            plan = fake_plan(staging=root)
            decision = await runtime.admit(plan)
            assert decision is None
            await runtime.execute(plan, noop_emit)
            print(
                "device mismatch:",
                f"observer={observer_devices[0]}, binding={runtime.unit_bindings['mock'][1]},",
                f"starts={unit.start_calls}",
            )
        finally:
            await runtime.close()


async def stale_attribution(root: Path) -> None:
    class TransientEvidence(FakeUnitController):
        fail = False

        def cgroup_pids(self):
            if self.fail and self.is_active():
                raise UnitError("fixture cgroup observation failed")
            return super().cgroup_pids()

    unit = TransientEvidence()
    harness = await make_harness(root, unit=unit).start()
    try:
        plan = fake_plan(staging=root)
        await harness.runtime.execute(plan, noop_emit)
        unit.add_pids(8101)
        harness.observer.add_compute_pid(8101)
        first = await harness.runtime.status()
        assert first["external_compute_count"] == 0
        harness.observer.remove_compute_pid(8101)
        unit.add_pids(8102)
        harness.observer.add_compute_pid(8102)
        unit.fail = True
        await harness.runtime.finish(plan.fence, keep_warm=False)
        final = await harness.runtime.status()
        print(
            f"earlier attribution then failed pre-stop read: finish succeeded, state={final['state']}"
        )
    finally:
        await harness.runtime.close()


def missing_sample(root: Path) -> None:
    with gpu_stack(root) as stack:
        calls = count_adapter_calls(stack.adapter)

        async def after_admit(_claim, _plan):
            stack.observer.fail(1)

        stack.container.dispatcher._after_admit = after_admit
        accepted = submit_ok(stack.api, OPERATOR, "audit-one-lost-sample")
        final = wait_terminal(stack.api, OPERATOR, accepted["id"])
        print(
            "one missing sample just after admission:",
            f"{final['state']}/{final['error']['code']},",
            f"worker starts={stack.unit.start_calls}, load/run={calls['load']}/{calls['run']}",
        )


def writer_exceeds_busy_timeout(root: Path) -> None:
    app = create_app(
        data_dir=root / "data",
        config_path=write_config(
            root / "studio.yaml",
            base_config(models=[{"id": "mock-image", "timeout_seconds": 1}]),
        ),
        profile="mock",
    )
    container = app.state.container
    barrier = threading.Event()
    release_commit = threading.Event()
    publication = threading.Event()
    publish = container.assets.publish_success

    async def before_commit(_job, _fence):
        barrier.set()
        assert await asyncio.to_thread(release_commit.wait, 3)

    def mark_publication(**kwargs):
        publication.set()
        return publish(**kwargs)

    container.dispatcher._before_commit = before_commit
    container.assets.publish_success = mark_publication
    with TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "audit-writer-busy-timeout")
        assert barrier.wait(3)
        with sqlite3.connect(root / "data/studio.db") as writer:
            writer.execute("BEGIN IMMEDIATE")
            release_commit.set()
            assert publication.wait(1)
            time.sleep(5.4)
            writer.rollback()
        final = wait_terminal(api, OPERATOR, accepted["id"])
        print(
            "1s job with 5.4s writer contention:",
            f"{final['state']}/{final['error']['code']}, public assets={len(final['artifact_ids'])}",
        )


def rename_and_capacity(root: Path) -> None:
    payload = png_checkerboard()
    limit = 2 * len(payload) - 1
    store = ObjectStore(root, replace(LimitsSettings(), store_bytes=limit, reserve_bytes=0))
    store.ensure_layout()
    first_before_write = threading.Event()
    second_passed_precheck = threading.Event()
    first_pre_rename = threading.Event()
    first_renamed = threading.Event()
    reader_saw_temp = threading.Event()
    temporary = None
    finalise = store._finalise_temp
    lstat = os.lstat
    write_all = objects._write_all
    check = store._check_capacity

    def pause_first_write(fd, data):
        if not first_before_write.is_set():
            first_before_write.set()
            assert second_passed_precheck.wait(3)
        write_all(fd, data)

    def check_before_materialising(size):
        check(size)
        if first_before_write.is_set() and not second_passed_precheck.is_set():
            second_passed_precheck.set()
            assert first_pre_rename.wait(3)

    def pause_first_rename(temp, target):
        nonlocal temporary
        if temporary is None:
            temporary = temp
            first_pre_rename.set()
            assert reader_saw_temp.wait(3)
            finalise(temp, target)
            first_renamed.set()
        else:
            finalise(temp, target)

    def stat_during_rename(path, *args, **kwargs):
        if temporary is not None and Path(path) == temporary and not first_renamed.is_set():
            reader_saw_temp.set()
            assert first_renamed.wait(3)
        return lstat(path, *args, **kwargs)

    store._finalise_temp = pause_first_rename
    store._check_capacity = check_before_materialising
    with (
        patch("studio.storage.objects._write_all", side_effect=pause_first_write),
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        first = executor.submit(store.put_bytes, payload)
        assert first_before_write.wait(3)
        with patch("studio.storage.objects.os.lstat", side_effect=stat_during_rename):
            second = executor.submit(store.put_bytes, payload)
            second.result(timeout=5)
        first.result(timeout=5)
    print(
        f"quota scan across rename: 2 saved, usage={store.usage()}, cap={limit}, reserved={store.reserved_bytes}"
    )


def invalid_pngs(root: Path) -> None:
    app = create_app(
        data_dir=root / "data",
        config_path=write_config(root / "studio.yaml", base_config()),
        profile="mock",
    )
    # An indexed image always requires a palette. These are tiny, inert data fixtures.
    no_palette = build_png(1, 1, 3, b"\x00\x00")
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    wrong_deflate = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", b"not a zlib stream")
        + png_chunk(b"IEND", b"")
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        indexed = import_asset(
            client, OPERATOR, "audit-indexed-png", no_palette, filename="indexed.png"
        )
        invalid = import_asset(
            client, OPERATOR, "audit-invalid-png", wrong_deflate, filename="deflate.png"
        )
    print(
        f"PNG with missing palette / invalid deflate: {indexed.status_code}/{invalid.status_code}"
    )


def main() -> None:
    cases = (
        delayed_readiness,
        actual_catalogue_schema,
        rejected_endpoint_still_probed,
        lambda root: asyncio.run(mismatched_device(root)),
        lambda root: asyncio.run(stale_attribution(root)),
        missing_sample,
        writer_exceeds_busy_timeout,
        rename_and_capacity,
        invalid_pngs,
    )
    for case in cases:
        with TemporaryDirectory(prefix="creation-audit-2f601bc-") as directory:
            case(Path(directory))


if __name__ == "__main__":
    main()
