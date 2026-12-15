"""Independent local diagnostics for 0d9a9ea.

Use temporary SQLite stores, mock workers and HTTP MockTransport only.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.contracts.runtime import Progress
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container
from tests.integration.recheck_support import AUDIO_MODEL, audio_stack
from tests.integration.support import (
    GPU_IMAGE_MODELS,
    OPERATOR,
    base_config,
    get_job,
    query_one,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)


def build_app(root: Path, **config_options):
    return create_app(
        data_dir=root / "data",
        config_path=write_config(root / "studio.yaml", base_config(**config_options)),
        profile="mock",
    )


def submit_audio(stack, key: str, duration: float):
    return stack.api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": "Audit fixture", "duration": duration},
        },
    )


def slow_readiness(root: Path) -> None:
    with audio_stack(root, readiness_seconds=0.05) as stack:
        client = stack.adapter.client
        assert client is not None
        transport = client._transport
        respond = transport.handler
        times = {}

        async def handler(request):
            path = request.url.path
            if stack.unit.is_active() and path == "/health":
                times["health"] = time.monotonic()
                await asyncio.sleep(0.15)
            elif path == "/models/load":
                times["load"] = time.monotonic()
            return respond(request)

        transport.handler = handler
        accepted = submit_audio(stack, "next-audit-slow-readiness", 1)
        assert accepted.status_code == 202
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])
        elapsed = times["load"] - times["health"]
        print(
            "readiness window=0.05s and first successful response delayed by 0.15s:",
            f"{final['state']}, first probe to load={elapsed:.3f}s,",
            f"generate={stack.upstream.paths.count('/audio/generate')}",
        )


def partial_probe_receives_auth_denial(root: Path) -> None:
    with audio_stack(root, readiness_seconds=0.16) as stack:
        client = stack.adapter.client
        assert client is not None
        transport = client._transport
        respond = transport.handler
        paths = []

        def handler(request):
            if stack.unit.is_active():
                paths.append(request.url.path)
                if request.url.path == "/health":
                    return httpx.Response(401)
                if request.url.path == "/models":
                    raise httpx.ConnectError("local diagnostic fixture", request=request)
            return respond(request)

        transport.handler = handler
        accepted = submit_audio(stack, "next-audit-auth-denial", 1)
        assert accepted.status_code == 202
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])
        print(
            "health=401 then model catalogue disconnect:",
            f"health={paths.count('/health')}, models={paths.count('/models')},",
            f"load/generate={paths.count('/models/load')}/{paths.count('/audio/generate')},",
            f"code={final['error']['code']}",
        )


def schema_after_failed_generation(root: Path) -> None:
    with audio_stack(root, idle_seconds=60) as stack:
        client = stack.adapter.client
        assert client is not None
        transport = client._transport
        respond = transport.handler

        def handler(request):
            if request.url.path == "/audio/generate":
                return httpx.Response(500)
            return respond(request)

        transport.handler = handler
        accepted = submit_audio(stack, "next-audit-observed-schema", 1)
        assert accepted.status_code == 202
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])
        assert final["state"] == "FAILED"
        model = stack.api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
        rest_max = model.raise_for_status().json()["input_schema"]["properties"]["duration"][
            "maximum"
        ]
        adapter_max = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"][
            "maximum"
        ]
        print(
            "qualified load then HTTP generation failure:",
            f"REST max={rest_max}, adapter max={adapter_max},",
            f"4s submit={submit_audio(stack, 'next-audit-stale-schema', 4).status_code}",
        )


def unreserved_staging(root: Path) -> None:
    cap = 100
    app = build_app(root, limits={"store_bytes": cap + 1, "reserve_bytes": 1})
    container = app.state.container
    peak = {}

    async def after_execute(_claim, _result):
        peak["usage"] = container.objects.usage()
        peak["reserved"] = container.objects.reserved_bytes

    container.dispatcher._after_execute = after_execute
    with TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "next-audit-staging-budget")
        final = wait_terminal(api, OPERATOR, accepted["id"])
        print(
            "ordinary mock output before collection:",
            f"cap={cap}, usage={peak['usage']}, reserved={peak['reserved']},",
            f"final={final['state']}/{final['error']['code']},",
            f"public assets={len(final['artifact_ids'])}",
        )


async def publication_after_shutdown(root: Path) -> None:
    app = build_app(root)
    old = app.state.container
    publishing = threading.Event()
    commit = threading.Event()
    completed = threading.Event()
    publish = old.assets.publish_success
    result = {}

    def delayed_publish(**kwargs):
        publishing.set()
        try:
            assert commit.wait(4)
            result["assets"] = len(publish(**kwargs))
        finally:
            completed.set()

    old.assets.publish_success = delayed_publish
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                trust_env=False,
            ) as api,
        ):
            response = await api.post(
                "/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": "next-audit-shutdown-publish"},
                json={
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "Audit fixture"},
                },
            )
            assert response.status_code == 202
            job_id = response.json()["id"]
            assert await asyncio.to_thread(publishing.wait, 4)
        # The original ASGI lifespan is closed, but its to_thread write still waits.
        assert not completed.is_set()
        assert old._store_lock is None
        new = create_app(
            data_dir=root / "data",
            config_path=root / "studio.yaml",
            profile="mock",
        ).state.container
        new.acquire_store()
        try:
            state_before = query_one(root / "data", "SELECT state FROM jobs WHERE id=?", (job_id,))
            commit.set()
            assert await asyncio.to_thread(completed.wait, 4)
            state_after = query_one(root / "data", "SELECT state FROM jobs WHERE id=?", (job_id,))
            print(
                "write after original lifespan and lock release:",
                f"new owner acquired lock, {state_before}->{state_after},",
                f"old thread committed {result['assets']} assets",
            )
        finally:
            new.release_store()
    finally:
        commit.set()


def cpu_queue_during_gpu_stop(root: Path) -> None:
    app = build_app(root, models=[*GPU_IMAGE_MODELS, {"id": "mock-audio", "lane": "cpu"}])
    container = app.state.container
    reached_stop = threading.Event()
    stop_allowed = threading.Event()

    class HeldStop(FakeUnitController):
        def stop(self, grace_seconds):
            if self.is_active():
                reached_stop.set()
                assert stop_allowed.wait(4)
            super().stop(grace_seconds)

    unit = HeldStop()
    container.runtime = RuntimeService(
        container.settings.runtime,
        container.adapters,
        units=unit,
        auto_monitor=False,
    )

    with TestClient(app) as api:
        gpu = submit_ok(api, OPERATOR, "next-audit-held-gpu-stop", simulate="stall")
        wait_job(api, OPERATOR, gpu["id"], ("RUNNING",))
        cancel = api.post(f"/v1/jobs/{gpu['id']}/cancel", headers=OPERATOR)
        assert cancel.status_code == 200
        assert reached_stop.wait(3)
        try:
            cpu = submit_ok(api, OPERATOR, "next-audit-independent-cpu", model="mock-audio")
            time.sleep(1.25)
            while_stopping = get_job(api, OPERATOR, cpu["id"])["state"]
        finally:
            stop_allowed.set()
        after = wait_terminal(api, OPERATOR, cpu["id"])
        print(
            f"CPU submission while owned GPU stop is held: {while_stopping};",
            f"after release={after['state']}",
        )


async def progress_updates_in_one_tick(root: Path) -> None:
    clock = FakeClock()
    runtime = FakeRuntime()
    core = build_container(root, runtime=runtime, adapter=FakeAdapter(), clock=clock)
    job = core.jobs.submit(
        core.settings.principal("operator"),
        {
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "Audit fixture"},
        },
        "next-audit-progress-rate",
    )
    job_id = job["id"]
    runtime.script(job_id, hold_at="RUNNING")
    try:
        await core.dispatcher.tick()
        await runtime.wait_paused(job_id)
        record = core.jobs.public(job_id)
        assert record["state"] == "RUNNING"
        fence = core.jobs.row(job_id)["fence"]
        clock.advance(2)
        updates = [
            core.jobs.record_progress(job_id, fence, Progress("RUNNING", f"phase_{i}", 50.0 + i))
            for i in range(4)
        ]
        revision_bump = core.jobs.public(job_id)["revision"] - record["revision"]
        runtime.release(job_id)
        await core.dispatcher.drain()
        final = core.jobs.public(job_id)["state"]
        print(
            f"progress in one clock tick: accepted={sum(updates)}/4, revision increased by "
            f"{revision_bump}; final={final}, retained marks={len(core.jobs._progress_marks)}"
        )
    finally:
        await core.aclose()


def main() -> None:
    cases = (
        slow_readiness,
        partial_probe_receives_auth_denial,
        schema_after_failed_generation,
        unreserved_staging,
        lambda root: asyncio.run(publication_after_shutdown(root)),
        cpu_queue_during_gpu_stop,
        lambda root: asyncio.run(progress_updates_in_one_tick(root)),
    )
    for case in cases:
        with TemporaryDirectory(prefix="creation-audit-0d9a9ea-") as scratch:
            case(Path(scratch))


if __name__ == "__main__":
    main()
