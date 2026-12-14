"""Bounded local diagnostics for the independent 58e1d50 audit.

Run as PYTHONPATH=. .venv/bin/python audit/recheck-58e1d50/verify.py
"""

from __future__ import annotations

import asyncio
import sqlite3
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from studio.api.fixtures import png_checkerboard
from studio.app import create_app
from studio.contracts.runtime import ArtifactCandidate, Result
from studio.core.config import LimitsSettings
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController, UnitError
from studio.storage.objects import ObjectStore
from tests.backends.test_stable_audio_http import MODEL_REPO, MODEL_REVISION, TOKEN, Upstream
from tests.integration.support import OPERATOR, base_config, contract_validator, write_config
from tests.runtime.conftest import fake_plan, make_harness, noop_emit

UNIT = "creation-audio-fixture.service"
DEVICE = "GPU-0000-fixture"
ENDPOINT = "http://127.0.0.1:9"


def build_app(root, config):
    return create_app(
        data_dir=root / "data",
        config_path=write_config(root / "config.yaml", config),
        profile="mock",
    )


def submit(api, model="mock-image"):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": "independent-submission"},
        json={
            "project_id": "demo",
            "model": {"id": model, "version": "1"},
            "parameters": {"prompt": "Local audit fixture"},
        },
    )


def terminal(api, job_id):
    limit = time.monotonic() + 7
    while time.monotonic() < limit:
        result = api.get("/v1/jobs/" + job_id, headers=OPERATOR).raise_for_status().json()
        if result["state"] in ("SUCCEEDED", "CANCELLED", "FAILED", "INTERRUPTED"):
            return result
        time.sleep(0.025)
    raise AssertionError("fixture job did not settle")


def audio_composition(root, *, bad_binding):
    token = root / "token"
    token.touch(mode=0o600)
    token.write_text(TOKEN, encoding="utf-8")
    runtime_config = {
        "lock_path": str(root / "gpu.lock"),
        "device_uuid": DEVICE,
        "units": {"stable-audio": UNIT},
        "backends": {
            "stable-audio": {
                "unit": UNIT,
                "device_uuid": DEVICE,
                "endpoint": "http://127.0.0.1:10" if bad_binding else ENDPOINT,
            }
        },
    }
    config = base_config(runtime=runtime_config)
    config["profiles"]["mock"]["backends"]["stable-audio"] = {
        "type": "http",
        "enabled": True,
        "availability": "ready",
        "installation": "installed",
        "base_url": ENDPOINT,
        "unit": UNIT,
        "device_uuid": DEVICE,
        "token_file": str(token),
        "model_repo": MODEL_REPO,
        "model_revision": MODEL_REVISION,
        "peak_vram_mib": 1024,
    }
    app = build_app(root, config)
    container = app.state.container
    unit = FakeUnitController(UNIT, active=True)
    container.runtime = RuntimeService(
        container.settings.runtime, container.adapters, units={UNIT: unit}, auto_monitor=False
    )
    adapter = container.adapters["stable-audio"]
    upstream = Upstream()
    upstream.health_max_duration = 3

    def transport(request):
        if not unit.is_active():
            raise httpx.ConnectError("fixture unit stopped", request=request)
        return upstream(request)

    asyncio.run(adapter.aclose())
    adapter._client = httpx.AsyncClient(
        base_url=ENDPOINT, transport=httpx.MockTransport(transport), trust_env=False
    )
    try:
        with TestClient(app) as api:
            if bad_binding:
                print(
                    "rejected binding:",
                    f"degraded={container.runtime_degraded}",
                    f"fake stop calls={len(unit.stop_calls)}",
                )
                return
            path = "/v1/models/stable-audio/1"
            model = api.get(path, headers=OPERATOR).raise_for_status().json()
            first = submit(api, "stable-audio")
            print(
                "managed lifecycle fixture:",
                f"unit active={unit.is_active()}",
                f"catalog={model['availability']}",
                f"submit={first.status_code}",
                f"starts={unit.start_calls}",
            )
            unit.start()  # Fake service recovery, with no OS or network action.
            backends = api.get("/v1/backends", headers=OPERATOR).raise_for_status().json()
            health = next(
                item["health"] for item in backends["items"] if item["id"] == "stable-audio"
            )
            current = api.get(path, headers=OPERATOR).raise_for_status().json()
            public_duration = current["input_schema"]["properties"]["duration"]
            local_duration = adapter.describe()[0]["input_schema"]["properties"]["duration"]
            print(
                "after fixture health recovery:",
                f"backend={health}",
                f"catalog={current['availability']}",
                f"submit={submit(api, 'stable-audio').status_code}",
                f"public max={public_duration['maximum']}",
                f"adapter max/default={local_duration['maximum']}/{local_duration['default']}",
            )
    finally:
        asyncio.run(adapter.aclose())


async def admission_and_recovery(root):
    harness = await make_harness(root).start()
    try:
        plan = fake_plan(staging=root)
        assert await harness.runtime.admit(plan) is None
        reason = "fixture low VRAM and new compute"
        harness.observer.configure(free_mib=1, temperature_c=90)
        harness.observer.add_compute_pid(8080)
        assert await harness.runtime.admit(plan) in {"gpu_external", "gpu_thermal", "gpu_memory"}
        await harness.runtime.execute(plan, noop_emit)
        print(f"post-admission {reason}: worker starts={harness.unit.start_calls}")
    finally:
        await harness.runtime.close()

    class CgroupUnavailableBeforeStop(FakeUnitController):
        def cgroup_pids(self):
            if self.is_active():
                raise UnitError("fixture cannot attribute running worker")
            return super().cgroup_pids()

    unit = CgroupUnavailableBeforeStop()
    harness = await make_harness(root, unit=unit).start()
    try:
        plan = fake_plan(staging=root)
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.add_compute_pid(8081)
        await harness.runtime.finish(plan.fence, keep_warm=False)
        document = await harness.runtime.status()
        print(
            "unknown pre-stop cgroup with surviving compute:",
            f"finish returned success; state={document['state']}",
        )
    finally:
        await harness.runtime.close()


def deadline_under_writer_lock(root):
    app = build_app(root, base_config(models=[{"id": "mock-image", "timeout_seconds": 1}]))
    container = app.state.container
    barrier = threading.Event()
    allow = threading.Event()
    publish_entered = threading.Event()
    publish = container.assets.publish_success

    async def before_commit(job_id, fence):
        barrier.set()
        if not await asyncio.to_thread(allow.wait, 2):
            raise AssertionError("writer fixture did not reach the barrier")

    def publish_after_barrier(**kwargs):
        publish_entered.set()
        return publish(**kwargs)

    container.dispatcher._before_commit = before_commit
    container.assets.publish_success = publish_after_barrier
    with TestClient(app) as api:
        accepted = submit(api).raise_for_status().json()
        assert barrier.wait(4)
        with sqlite3.connect(root / "data/studio.db") as writer:
            writer.execute("BEGIN IMMEDIATE")
            allow.set()
            assert publish_entered.wait(0.5)
            time.sleep(1.25)
            writer.rollback()
        final = terminal(api, accepted["id"])
        print(
            "1s job, SQLite write lock held 1.25s after publication starts:",
            f"{final['state']}, asset_count={len(final['artifact_ids'])}",
        )


def concurrent_quota(root):
    payload = png_checkerboard()
    limit = 2 * len(payload) - 1
    store = ObjectStore(root, replace(LimitsSettings(), store_bytes=limit, reserve_bytes=0))
    store.ensure_layout()
    original = store._check_capacity
    barrier = threading.Barrier(2)

    def check_then_wait(size):
        original(size)
        barrier.wait(2)

    store._check_capacity = check_then_wait
    with ThreadPoolExecutor(max_workers=2) as pool:
        saved = list(pool.map(store.put_bytes, [payload, payload]))
    print(
        "two concurrent writes after checking the same quota:",
        f"{len(saved)} saved, usage={store.usage()}, limit={limit}",
    )


def preview_only(root):
    app = build_app(root, base_config(models=[{"id": "mock-image"}]))

    async def run(plan, emit):
        filename = "fixture.png"
        (plan.staging / filename).write_bytes(png_checkerboard())
        artifact = ArtifactCandidate(filename, "preview", "png", "image/png", "image", (), {})
        return Result([artifact], None, None, {})

    app.state.container.adapters["mock"].run = run
    with TestClient(app) as api:
        accepted = submit(api).raise_for_status().json()
        final = terminal(api, accepted["id"])
        print(
            "valid bytes with preview-only adapter output:",
            f"{final['state']}, artifact_ids={final['artifact_ids']}, "
            f"Job contract valid={contract_validator('Job').is_valid(final)}",
        )


def incomplete_png_scanline(root):
    """A 1x1 RGB PNG container whose compressed stream has no scanline."""
    app = build_app(root, base_config())

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    image = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b""))
        + chunk(b"IEND", b"")
    )
    with TestClient(app) as api:
        response = api.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "incomplete.png"},
            content=image,
            headers={
                **OPERATOR,
                "Idempotency-Key": "independent-png-scanline",
                "Content-Type": "application/octet-stream",
            },
        )
    print(f"1x1 RGB PNG with an empty image stream: import={response.status_code}")


def main():
    cases = (
        ("audio", lambda root: audio_composition(root, bad_binding=False)),
        ("binding", lambda root: audio_composition(root, bad_binding=True)),
        ("admission", lambda root: asyncio.run(admission_and_recovery(root))),
        ("deadline", deadline_under_writer_lock),
        ("quota", concurrent_quota),
        ("preview", preview_only),
        ("incomplete-png", incomplete_png_scanline),
    )
    for name, test in cases:
        with TemporaryDirectory(prefix=f"creation-recheck-{name}-") as scratch:
            test(Path(scratch))


if __name__ == "__main__":
    main()
