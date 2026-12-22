"""Operator-run A16 desktop acceptance for the opt-in shared GPU policy.

This script never stops or signals external compute processes and never touches
the existing Stable Sound container or ComfyUI service.  It uses a disposable
data root, a uniquely named temporary user systemd unit, a read-only existing
Stable Audio 3 model cache, and a temporary compatibility shim in a copied
service directory (the repository's existing Stable Sound API is not modified).

Run from the repository root with the repo virtualenv:

    PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B \
      audit/a16-live/verify_shared_desktop.py \
      --site-packages /tmp/opencode/a16-site \
      --python <host-python-with-torch-in-site-packages> \
      --output /tmp/opencode/a16_shared_result.json
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import wave
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from studio.contracts.runtime import RuntimeFault
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import NvidiaSmiObserver, Sample
from studio.runtime.runtime import AdmissionWithdrawn, RuntimeService
from studio.runtime.units import FakeUnitController, SystemdUnitController, UnitError
from tests.integration.support import (
    OPERATOR,
    base_config,
    write_config,
)

SERVICE_REVISION = "d4d3579395a8ac0df4ab13b5b1d7138ce7290f81"
MODEL_REPO = "stabilityai/stable-audio-3-medium"
PROMPT = "A short bright electronic chime, clean single note"
MIB = 1024 * 1024


def _safe_sample(sample: Sample | None) -> dict[str, object]:
    if sample is None:
        return {"complete": False}
    pids = sorted(sample.compute_pids) if sample.compute_pids is not None else None
    return {
        "complete": sample.complete,
        "total_mib": sample.total_mib,
        "free_mib": sample.free_mib,
        "temperature_c": sample.temperature_c,
        "compute_pids_count": None if pids is None else len(pids),
        "compute_pids": pids,
    }


def _observer(device: str) -> NvidiaSmiObserver:
    return NvidiaSmiObserver(device)


def _sample(device: str) -> dict[str, object]:
    sample = _observer(device).sample()
    if sample is None or not sample.complete:
        raise RuntimeError("NVML sample unavailable or incomplete")
    return _safe_sample(sample)


def _strict_real_check(device: str, root: Path, peak: int) -> dict[str, object]:
    async def run() -> dict[str, object]:
        unit = FakeUnitController("a16-strict-fake-unit.service")
        runtime = RuntimeService(
            {
                "mode": "nvml",
                "device_uuid": device,
                "lock_path": str(root / "strict-gpu.lock"),
                "unit": unit.name,
                "external_compute_policy": "strict",
                "idle_seconds": 60,
                "warm_vram_headroom_mib": 1024,
                "stop_grace_seconds": 15,
                "recovery_grace_seconds": 10,
                "sample_interval_seconds": 1,
            },
            {"mock": FakeAdapter()},
            observer=_observer(device),
            units=unit,
            auto_monitor=False,
        )
        await runtime.start()
        try:
            unit.start_calls = 0
            unit.stop_calls = []
            status = await runtime.status()
            plan = fake_plan(peak_vram_mib=peak, fence="a16-strict-probe")
            reason = await runtime.admit(plan)
            execute_fault = None
            try:
                await runtime.execute(plan, lambda _p: asyncio.sleep(0))
            except AdmissionWithdrawn as exc:
                execute_fault = {"code": exc.code, "wait_reason": exc.wait_reason}
            assert status["state"] == "BLOCKED_EXTERNAL", status
            assert reason == "gpu_external", reason
            assert execute_fault is not None and execute_fault["wait_reason"] == "gpu_external"
            assert unit.start_calls == 0 and unit.stop_calls == []
            return {
                "state": status["state"],
                "external_compute_count": status["external_compute_count"],
                "admit_reason": reason,
                "execute_fault": execute_fault,
                "unit_start_calls": unit.start_calls,
                "unit_stop_calls": unit.stop_calls,
            }
        finally:
            await runtime.close()

    return asyncio.run(run())


class _CollapseObserver:
    def __init__(self, device: str) -> None:
        self._observer = NvidiaSmiObserver(device)
        self.armed = False
        self.calls = 0

    def sample(self) -> Sample | None:
        self.calls += 1
        sample = self._observer.sample()
        if sample is None:
            return None
        if self.armed:
            return replace(sample, free_mib=2047)
        return sample


def _shared_recheck_check(device: str, root: Path, peak: int) -> dict[str, object]:
    async def run() -> dict[str, object]:
        observer = _CollapseObserver(device)
        unit = FakeUnitController("a16-recheck-fake-unit.service")
        runtime = RuntimeService(
            {
                "mode": "nvml",
                "device_uuid": device,
                "lock_path": str(root / "recheck-gpu.lock"),
                "unit": unit.name,
                "external_compute_policy": "shared",
                "idle_seconds": 60,
                "warm_vram_headroom_mib": 1024,
                "stop_grace_seconds": 15,
                "recovery_grace_seconds": 10,
                "sample_interval_seconds": 1,
            },
            {"mock": FakeAdapter()},
            observer=observer,
            units=unit,
            auto_monitor=False,
        )
        await runtime.start()
        try:
            unit.start_calls = 0
            unit.stop_calls = []
            plan = fake_plan(peak_vram_mib=peak, fence="a16-recheck-probe")
            reason = await runtime.admit(plan)
            assert reason is None, reason
            observer.armed = True
            with contextlib.suppress(RuntimeFault):
                await runtime.execute(plan, lambda _p: asyncio.sleep(0))
            fault = None
            try:
                await runtime.execute(plan, lambda _p: asyncio.sleep(0))
            except AdmissionWithdrawn as exc:
                fault = {"code": exc.code, "wait_reason": exc.wait_reason}
            assert fault is not None and fault["wait_reason"] == "gpu_memory", fault
            assert unit.start_calls == 0 and unit.stop_calls == []
            return {
                "admit_reason": reason,
                "execute_fault": fault,
                "unit_start_calls": unit.start_calls,
                "unit_stop_calls": unit.stop_calls,
                "observer_calls": observer.calls,
            }
        finally:
            await runtime.close()

    return asyncio.run(run())


def _real_allocation_recheck(
    *,
    device: str,
    root: Path,
    site_packages: Path,
    python: str,
    peak_mib: int,
    headroom_mib: int,
    allocation_mib: int,
) -> dict[str, object]:
    """Real external CUDA allocation between admit and execute; self-exiting.

    The helper process is a disposable fixture that allocates GPU memory and
    exits on its own after a short hold.  No signal is sent to it.
    """

    script = root / "a16_allocate_fixture.py"
    trigger = root / "a16_allocate_trigger"
    ready = root / "a16_allocate_ready"
    script.write_text(
        """import sys, time
from pathlib import Path
import torch
trigger, ready = map(Path, sys.argv[1:3])
size_mib = int(sys.argv[3])
hold = float(sys.argv[4])
while not trigger.exists():
    time.sleep(0.05)
elements = size_mib * 1024 * 1024 // 4
tensor = torch.empty(elements, dtype=torch.float32, device="cuda")
tensor.fill_(1.0)
torch.cuda.synchronize()
ready.write_text(str(elements * 4))
time.sleep(hold)
del tensor
torch.cuda.synchronize()
""",
        encoding="utf-8",
    )
    import os as _os

    env = dict(_os.environ)
    env["PYTHONPATH"] = str(site_packages)
    env["CUDA_VISIBLE_DEVICES"] = device
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        [python, "-B", str(script), str(trigger), str(ready), str(allocation_mib), "4"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    async def run() -> dict[str, object]:
        unit = FakeUnitController("a16-real-recheck-fake.service")
        runtime = RuntimeService(
            {
                "mode": "nvml",
                "device_uuid": device,
                "lock_path": str(root / "real-recheck.lock"),
                "unit": unit.name,
                "external_compute_policy": "shared",
                "idle_seconds": 60,
                "warm_vram_headroom_mib": headroom_mib,
                "stop_grace_seconds": 15,
                "recovery_grace_seconds": 10,
                "sample_interval_seconds": 1,
            },
            {"mock": FakeAdapter()},
            observer=NvidiaSmiObserver(device),
            units=unit,
            auto_monitor=False,
        )
        await runtime.start()
        try:
            unit.start_calls = 0
            unit.stop_calls = []
            plan = fake_plan(peak_vram_mib=peak_mib, fence="a16-real-recheck")
            admit_reason = await runtime.admit(plan)
            assert admit_reason is None, admit_reason
            before_alloc = _sample(device)
            trigger.write_text("allocate", encoding="utf-8")
            deadline = time.monotonic() + 25
            allocated = None
            while time.monotonic() < deadline:
                sample = _sample(device)
                if ready.exists() and int(sample["free_mib"]) < peak_mib + headroom_mib:
                    allocated = sample
                    break
                await asyncio.sleep(0.1)
            if allocated is None:
                raise TimeoutError("disposable allocator did not reduce free MiB")
            fault = None
            try:
                await runtime.execute(plan, lambda _p: asyncio.sleep(0))
            except AdmissionWithdrawn as exc:
                fault = {"code": exc.code, "wait_reason": exc.wait_reason}
            assert fault is not None and fault["wait_reason"] == "gpu_memory", fault
            assert unit.start_calls == 0 and unit.stop_calls == []
            return {
                "admit_reason": admit_reason,
                "free_before_allocation_mib": before_alloc["free_mib"],
                "free_after_allocation_mib": allocated["free_mib"],
                "admission_threshold_mib": peak_mib + headroom_mib,
                "execute_fault": fault,
                "unit_start_calls": unit.start_calls,
                "unit_stop_calls": unit.stop_calls,
            }
        finally:
            await runtime.close()

    try:
        result = asyncio.run(run())
        exit_code = proc.wait(timeout=30)
    finally:
        if not trigger.exists():
            trigger.write_text("allocate", encoding="utf-8")
        with contextlib.suppress(Exception):
            proc.wait(timeout=10)
    result["fixture_exit_code"] = exit_code
    result["fixture_self_exited"] = exit_code == 0
    recovery_deadline = time.monotonic() + 15
    while time.monotonic() < recovery_deadline:
        sample = _sample(device)
        if int(sample["free_mib"]) >= peak_mib + headroom_mib:
            result["free_after_exit_mib"] = sample["free_mib"]
            break
        time.sleep(0.1)
    else:
        raise AssertionError("free MiB did not recover after allocator exit")
    assert result["fixture_exit_code"] == 0
    return result


def _validate_live_wav_bytes(data: bytes) -> dict[str, object]:
    with wave.open(io.BytesIO(data)) as wav:
        info = {
            "channels": wav.getnchannels(),
            "sample_rate": wav.getframerate(),
            "frames": wav.getnframes(),
            "width": wav.getsampwidth(),
        }
        frames = wav.readframes(wav.getnframes())
    assert info == {"channels": 2, "sample_rate": 44100, "frames": 44100, "width": 2}, info
    assert frames and any(frames)
    return {**info, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _validate_live_wav(path: Path) -> dict[str, object]:
    return _validate_live_wav_bytes(path.read_bytes())


def _run_profile_switch_acceptance(
    *,
    device: str,
    root: Path,
    service_root_a: Path,
    service_root_b: Path,
    unit_a: str,
    unit_b: str,
    port_a: int,
    port_b: int,
    token_a: str,
    token_b: str,
    peak_mib: int,
    headroom_mib: int,
    baseline: dict[str, object],
) -> dict[str, object]:
    """Switch reuse_key across two managed profiles sharing the model cache.

    Two disposable units run the same copied service and existing offline model
    cache on separate ports.  A direct production RuntimeService/Adapter pair
    executes profile A to a warm state, then profile B with a different
    reuse_key.  The switch must stop and verify A before starting B and loading
    the model again from the shared cache.
    """

    from studio.backends.stable_audio import StableAudioAdapter
    from studio.contracts.runtime import Plan
    from studio.core.jobs import json_sha256

    root.mkdir(parents=True, exist_ok=True)
    backend_a_id = "profile-a"
    backend_b_id = "profile-b"

    def backend_config(backend_id: str, unit: str, port: int, service_root: Path) -> dict[str, object]:
        return {
            "type": "http",
            "driver": "stable-audio",
            "enabled": True,
            "base_url": f"http://127.0.0.1:{port}",
            "token_file": str(service_root / "api-token"),
            "unit": unit,
            "device_uuid": device,
            "model": "medium",
            "model_repo": MODEL_REPO,
            "model_revision": SERVICE_REVISION,
            "request_timeout_seconds": 15,
            "service_max_duration": 30,
            "poll_interval_seconds": 0.2,
            "cancel_confirm_seconds": 15,
            "readiness_seconds": 30,
            "installation": "installed",
            "availability": "ready",
            "peak_vram_mib": peak_mib,
            "timeout_seconds": 180,
        }

    backend_a = backend_config(backend_a_id, unit_a, port_a, service_root_a)
    backend_b = backend_config(backend_b_id, unit_b, port_b, service_root_b)
    runtime_config: dict[str, object] = {
        "mode": "nvml",
        "device_uuid": device,
        "lock_path": str(root / "switch-gpu.lock"),
        "unit_scope": "user",
        "external_compute_policy": "shared",
        "idle_seconds": 60,
        "thermal_limit_c": 80,
        "thermal_release_c": 75,
        "stop_grace_seconds": 15,
        "recovery_grace_seconds": 10,
        "cancel_grace_seconds": 20,
        "warm_vram_headroom_mib": headroom_mib,
        "sample_interval_seconds": 1,
        "stale_sample_seconds": 6,
        "units": {backend_a_id: unit_a, backend_b_id: unit_b},
        "backends": {
            backend_a_id: {
                "unit": unit_a,
                "device_uuid": device,
                "endpoint": f"http://127.0.0.1:{port_a}",
                "lane": "gpu",
            },
            backend_b_id: {
                "unit": unit_b,
                "device_uuid": device,
                "endpoint": f"http://127.0.0.1:{port_b}",
                "lane": "gpu",
            },
        },
    }

    def make_plan(
        plan_backend: str,
        backend_settings: dict[str, object],
        *,
        fence: str,
        seed: int,
    ) -> Plan:
        reuse_payload = {
            "backend_id": plan_backend,
            "profile": "nvml",
            "model_id": "stable-audio",
            "model_version": "1",
            "lane": "gpu",
            "peak_vram_mib": peak_mib,
            "load_settings": json_sha256(backend_settings),
        }
        return Plan(
            job_id=f"job-{fence}",
            fence=fence,
            backend_id=plan_backend,
            model_id="stable-audio",
            model_version="1",
            reuse_key=json_sha256(reuse_payload),
            lane="gpu",
            peak_vram_mib=peak_mib,
            timeout_seconds=180,
            parameters={
                "prompt": PROMPT,
                "duration": 1.0,
                "seed": seed,
                "steps": 8,
                "ogg": False,
            },
            inputs={},
            staging=root / f"staging-{fence}",
        )

    adapter_a = StableAudioAdapter(backend_a_id, backend_a)
    adapter_b = StableAudioAdapter(backend_b_id, backend_b)
    plan_a = make_plan(backend_a_id, backend_a, fence="a16-switch-a", seed=309101)
    plan_b = make_plan(backend_b_id, backend_b, fence="a16-switch-b", seed=309102)
    assert plan_a.reuse_key != plan_b.reuse_key

    trace: dict[str, list[dict[str, object]]] = {"a": [], "b": []}
    snapshot: dict[str, object] = {}
    state: dict[str, object] = {"pid_a": None}

    class _TracingSystemdUnitController(SystemdUnitController):
        def __init__(self, name: str, tag: str, before_start=None) -> None:
            super().__init__(name, scope="user")
            self._tag = tag
            self._before_start = before_start

        def start(self) -> None:
            trace[self._tag].append({"event": "start_call", "t": time.monotonic()})
            if self._before_start is not None:
                self._before_start()
            super().start()
            trace[self._tag].append({"event": "start_return", "t": time.monotonic()})

        def stop(self, grace_seconds: float) -> None:
            trace[self._tag].append(
                {"event": "stop_call", "t": time.monotonic(), "grace_seconds": grace_seconds}
            )
            try:
                super().stop(grace_seconds)
            except Exception as exc:
                trace[self._tag].append(
                    {
                        "event": "stop_error",
                        "t": time.monotonic(),
                        "error": type(exc).__name__,
                    }
                )
                raise
            trace[self._tag].append({"event": "stop_return", "t": time.monotonic()})

    def before_b_start() -> None:
        try:
            sample = _sample(device)
            unit_a_state = _unit_state(unit_a)
            unit_b_state = _unit_state(unit_b)
            pid_a = state["pid_a"]
            snapshot.update(
                {
                    "t": time.monotonic(),
                    "unit_a_active": unit_a_state["active"],
                    "unit_a_cgroup_pids": unit_a_state["cgroup_pids"],
                    "unit_a_managed_pid": pid_a,
                    "unit_a_pid_absent_from_nvml": (
                        pid_a not in sample["compute_pids"] if pid_a is not None else None
                    ),
                    "unit_b_active_before_start": unit_b_state["active"],
                    "nvml": sample,
                }
            )
        except Exception as exc:  # pragma: no cover - diagnostic path
            snapshot["error"] = type(exc).__name__

    controller_a = _TracingSystemdUnitController(unit_a, "a")
    controller_b = _TracingSystemdUnitController(
        unit_b, "b", before_start=before_b_start
    )

    async def run() -> dict[str, object]:
        runtime = RuntimeService(
            runtime_config,
            {backend_a_id: adapter_a, backend_b_id: adapter_b},
            observer=NvidiaSmiObserver(device),
            units={unit_a: controller_a, unit_b: controller_b},
            auto_monitor=False,
        )
        try:
            await runtime.start()
            initial_sample = _sample(device)
            assert set(initial_sample["compute_pids"]) == set(baseline["compute_pids"])
            assert not _unit_state(unit_a)["active"] and not _unit_state(unit_b)["active"]
            reuse_a = await runtime.admit(plan_a)
            assert reuse_a is None, reuse_a

            async def emit(_progress) -> None:
                return None

            result_a = await runtime.execute(plan_a, emit)
            await runtime.finish(plan_a.fence, keep_warm=True)
            await runtime.finish(plan_a.fence, keep_warm=True)
            warm_a = await runtime.status()
            assert warm_a["state"] == "RESIDENT_IDLE", warm_a
            unit_a_active = _unit_state(unit_a)
            sample_a_warm = _sample(device)
            assert unit_a_active["active"] is True and unit_a_active["cgroup_pids"]
            managed_a = sorted(
                set(sample_a_warm["compute_pids"]) & set(unit_a_active["cgroup_pids"])
            )
            assert managed_a, (sample_a_warm, unit_a_active)
            state["pid_a"] = managed_a[0]
            service_a_id = adapter_a._jobs.get(plan_a.fence)
            assert service_a_id
            service_a = _service_get(port_a, token_a, f"/jobs/{service_a_id}")
            wav_a = _validate_live_wav(plan_a.staging / "audio.wav")
            assert len(result_a.artifacts) == 1

            # Start tracing the switch only from this point.
            trace["a"].clear()
            trace["b"].clear()
            switch_started = time.monotonic()
            switch_reason = await runtime.admit(plan_b)
            assert switch_reason is None, switch_reason
            result_b = await runtime.execute(plan_b, emit)
            switch_elapsed = time.monotonic() - switch_started
            assert len(result_b.artifacts) == 1
            wav_b = _validate_live_wav(plan_b.staging / "audio.wav")
            service_b_id = adapter_b._jobs.get(plan_b.fence)
            assert service_b_id
            service_b = _service_get(port_b, token_b, f"/jobs/{service_b_id}")
            unit_b_running = _unit_state(unit_b)
            sample_b_running = _sample(device)
            assert unit_b_running["active"] is True and unit_b_running["cgroup_pids"]
            managed_b = sorted(
                set(sample_b_running["compute_pids"])
                & set(unit_b_running["cgroup_pids"])
            )
            assert managed_b, (sample_b_running, unit_b_running)
            await runtime.finish(plan_b.fence, keep_warm=False)
            final_status = await runtime.status()
            unit_b_final = _unit_state(unit_b)
            unit_a_final = _unit_state(unit_a)
            final_sample = _sample(device)
            assert final_status["state"] == "IDLE", final_status
            assert unit_a_final["active"] is False and unit_a_final["cgroup_pids"] == []
            assert unit_b_final["active"] is False and unit_b_final["cgroup_pids"] == []
            assert set(final_sample["compute_pids"]) == set(baseline["compute_pids"])
            assert snapshot.get("error") is None, snapshot
            assert snapshot["unit_a_active"] is False, snapshot
            assert snapshot["unit_a_cgroup_pids"] == [], snapshot
            assert snapshot["unit_a_pid_absent_from_nvml"] is True, snapshot
            assert snapshot["unit_b_active_before_start"] is False, snapshot

            events: list[dict[str, object]] = []
            for tag in ("a", "b"):
                for event in trace[tag]:
                    events.append(
                        {
                            "controller": tag,
                            **event,
                            "offset_seconds": round(
                                float(event["t"]) - switch_started, 3
                            ),
                        }
                    )
            events.sort(key=lambda item: float(item["t"]))
            for event in events:
                event.pop("t", None)
            def event_index(controller: str, name: str) -> int:
                return next(
                    index
                    for index, event in enumerate(events)
                    if event["controller"] == controller and event["event"] == name
                )

            assert (
                event_index("a", "stop_call")
                < event_index("a", "stop_return")
                < event_index("b", "start_call")
            ), events
            if "t" in snapshot:
                snapshot["offset_seconds"] = round(
                    float(snapshot.pop("t")) - switch_started, 3
                )
            return {
                "policy": "shared",
                "profiles": [backend_a_id, backend_b_id],
                "reuse_keys_differ": plan_a.reuse_key != plan_b.reuse_key,
                "existing_cache_shared_offline": True,
                "profile_a": {
                    "state_after_warm": warm_a["state"],
                    "external_compute_count": warm_a["external_compute_count"],
                    "unit_main_pid": unit_a_active["main_pid"],
                    "unit_cgroup_pids_count": len(unit_a_active["cgroup_pids"]),
                    "managed_compute_pids": managed_a,
                    "wav": wav_a,
                    "service_metrics": {
                        key: service_a["artifact"][key]
                        for key in (
                            "duration_seconds",
                            "model_load_seconds",
                            "model_load_peak_allocated_mib",
                            "inference_seconds",
                            "inference_peak_allocated_mib",
                            "inference_peak_reserved_mib",
                        )
                    },
                    "gpu": {
                        key: warm_a[key]
                        for key in ("free_mib", "temperature_c", "external_compute_count")
                    },
                    "nvml": sample_a_warm,
                },
                "switch": {
                    "elapsed_seconds": round(switch_elapsed, 2),
                    "events": events,
                    "before_profile_b_start": snapshot,
                    "service_b_metrics": {
                        key: service_b["artifact"][key]
                        for key in (
                            "duration_seconds",
                            "model_load_seconds",
                            "model_load_peak_allocated_mib",
                            "inference_seconds",
                            "inference_peak_allocated_mib",
                            "inference_peak_reserved_mib",
                        )
                    },
                    "profile_b_wav": wav_b,
                    "profile_b_unit_main_pid": unit_b_running["main_pid"],
                    "profile_b_unit_cgroup_pids_count": len(
                        unit_b_running["cgroup_pids"]
                    ),
                    "profile_b_managed_compute_pids": managed_b,
                    "profile_b_gpu": {
                        "free_mib": sample_b_running["free_mib"],
                        "temperature_c": sample_b_running["temperature_c"],
                        "external_compute_count": len(
                            set(sample_b_running["compute_pids"])
                            - set(managed_b)
                        ),
                    },
                    "profile_b_nvml": sample_b_running,
                },
                "final": {
                    "gpu_state": final_status["state"],
                    "external_compute_count": final_status["external_compute_count"],
                    "unit_a": unit_a_final,
                    "unit_b": unit_b_final,
                    "nvml": final_sample,
                },
            }
        finally:
            with contextlib.suppress(Exception):
                await runtime.close()
            with contextlib.suppress(Exception):
                await adapter_a.aclose()
            with contextlib.suppress(Exception):
                await adapter_b.aclose()

    return asyncio.run(run())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _systemctl(*args: str, timeout: float = 40.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _unit_state(unit: str) -> dict[str, object]:
    controller = SystemdUnitController(unit)
    try:
        active = bool(controller.is_active())
    except UnitError:
        active = True  # unknown is not proof of inactivity
    try:
        pids = sorted(int(pid) for pid in controller.cgroup_pids())
    except UnitError:
        pids = []
    return {"active": active, "cgroup_pids": pids, "main_pid": controller.main_pid()}


def _unit_active_raw(unit: str) -> str:
    result = _systemctl("is-active", unit, timeout=10)
    return result.stdout.strip() or f"exit:{result.returncode}"


def _service_get(port: int, token: str, path: str) -> dict[str, object]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def _existing_health() -> dict[str, object]:
    """Record only sanitised existing-service health fields (never argv/paths)."""

    out: dict[str, object] = {}
    try:
        with urllib.request.urlopen("http://127.0.0.1:8320/health", timeout=5) as response:
            body = json.load(response)
            out["stable_sound"] = {
                "status": response.status,
                "body": {
                    key: body.get(key)
                    for key in (
                        "status",
                        "cuda_available",
                        "default_model_cached",
                        "loaded_model",
                    )
                },
            }
    except Exception as exc:
        out["stable_sound"] = {"error": type(exc).__name__}
    try:
        with urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=5) as response:
            body = json.load(response)
            system = body.get("system") if isinstance(body, dict) else None
            system = system if isinstance(system, dict) else {}
            out["comfyui"] = {
                "status": response.status,
                "comfyui_version": system.get("comfyui_version"),
                "pytorch_version": system.get("pytorch_version"),
                "python_version": system.get("python_version"),
            }
    except Exception as exc:
        out["comfyui"] = {"error": type(exc).__name__}
    return out


def _prepare_service(
    *,
    root: Path,
    service_source: Path,
    cache: Path,
    site_packages: Path,
    python: str,
    unit: str,
    port: int,
    token: str,
    device: str,
) -> Path:
    service = root / "service"
    service.mkdir(parents=True, exist_ok=True)
    (root / "artifacts" / "audio").mkdir(parents=True, exist_ok=True)
    (root / "inputs").mkdir(parents=True, exist_ok=True)
    (service / "swagger").mkdir(parents=True, exist_ok=True)
    token_path = root / "api-token"
    token_path.write_text(token, encoding="utf-8")
    token_path.chmod(0o600)
    for name in ("api.py", "inference.py", "jobs.py"):
        source = (service_source / name).read_text(encoding="utf-8")
        if name == "api.py":
            health_old = '''        "loaded_model": jobs.engine.model_id,\n    }'''
            health_new = '''        "loaded_model": jobs.engine.model_id,\n        "service_max_duration": min(MAX_DURATION, MODELS[DEFAULT_MODEL][1]),\n    }'''
            assert health_old in source, "health compatibility anchor missing"
            source = source.replace(health_old, health_new, 1)
            metadata_old = '''@app.get(\n    "/artifacts/{artifact_id}/metadata", response_model=Artifact, dependencies=access\n)\ndef artifact_metadata(artifact_id: UUID4, jobs: Queue):\n    job = jobs.get(artifact_id)\n    if job is None or job.status != "succeeded" or job.artifact is None:\n        raise HTTPException(404, "Artifact not found.")\n    return job.artifact\n'''
            metadata_new = '''def _a16_artifact(artifact_id: UUID4, jobs: Queue):\n    job = jobs.get(artifact_id)\n    if job is None or job.status != "succeeded" or job.artifact is None:\n        raise HTTPException(404, "Artifact not found.")\n    return job.artifact\n\n\n@app.get("/artifacts/{artifact_id}/metadata", dependencies=access)\ndef artifact_metadata(artifact_id: UUID4, jobs: Queue):\n    import hashlib\n    artifact = _a16_artifact(artifact_id, jobs)\n    entries = []\n    for file in artifact.files:\n        data = (jobs.outputs / f"{artifact.artifact_id}.{file.format}").read_bytes()\n        entries.append({\n            "format": file.format,\n            "bytes": len(data),\n            "sha256": hashlib.sha256(data).hexdigest(),\n            "media_type": "audio/wav" if file.format == "wav" else "audio/ogg",\n        })\n    seed = artifact.parameters.seed\n    return {\n        "job_id": str(artifact.artifact_id),\n        "seed": seed if isinstance(seed, int) and not isinstance(seed, bool) else None,\n        "revision": artifact.model_revision,\n        "artifacts": entries,\n    }\n'''
            assert metadata_old in source, "metadata compatibility anchor missing"
            source = source.replace(metadata_old, metadata_new, 1)
            download_old = "    artifact = artifact_metadata(artifact_id, jobs)"
            download_new = "    artifact = _a16_artifact(artifact_id, jobs)"
            assert download_old in source, "download anchor missing"
            source = source.replace(download_old, download_new, 1)
            if "/models/load" not in source:
                source += '''\n\n@app.post("/models/load", dependencies=access)\ndef load_model(body: dict, jobs: Queue):\n    model = body.get("model") or DEFAULT_MODEL\n    if model not in MODELS:\n        raise HTTPException(404, "Unknown model.")\n    if not torch.cuda.is_available():\n        raise HTTPException(503, "CUDA GPU unavailable.")\n    if cached_model(model) is None:\n        raise HTTPException(503, "Model is not cached.")\n    return {"model": model, "revision": MODELS[model][0], "status": "accepted"}\n'''
        (service / name).write_text(source, encoding="utf-8")
    env = {
        "PYTHONPATH": str(site_packages),
        "SA3_ROOT": str(root),
        "SA3_PORT": str(port),
        "SA3_API_TOKEN_FILE": str(token_path),
        "SA3_SWAGGER_DIR": str(service / "swagger"),
        "SA3_DEFAULT_MODEL": "medium",
        "SA3_MAX_DURATION": "30",
        "SA3_IDLE_SECONDS": "300",
        "HF_HUB_CACHE": str(cache),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTORCH_NVML_BASED_CUDA_CHECK": "1",
        "CUDA_VISIBLE_DEVICES": device,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    environment = "".join(f'Environment="{key}={value}"\n' for key, value in env.items())
    manager = Path(f"/run/user/{os.getuid()}/systemd/user")
    manager.mkdir(parents=True, exist_ok=True)
    unit_name = unit if unit.endswith(".service") else f"{unit}.service"
    unit_file = manager / unit_name
    unit_file.write_text(
        f"""[Unit]\nDescription=Creation Studio A16 disposable dedicated Stable Audio\n[Service]\nType=simple\nWorkingDirectory={service}\nExecStart={python} -B -m uvicorn api:app --host 127.0.0.1 --port {port} --workers 1 --no-proxy-headers --limit-concurrency 32 --timeout-graceful-shutdown 5\n{environment}KillMode=control-group\nRestart=no\nTimeoutStopSec=15\nRuntimeMaxSec=600\n""",
        encoding="utf-8",
    )
    return unit_file


def _wait_for(predicate, timeout: float, interval: float = 0.1) -> float:
    started = time.monotonic()
    deadline = started + timeout
    while time.monotonic() < deadline:
        if predicate():
            return time.monotonic() - started
        time.sleep(interval)
    raise TimeoutError("condition not reached in time")


def _run_real_shared_acceptance(
    *,
    device: str,
    root: Path,
    unit: str,
    port: int,
    token: str,
    idle_seconds: int,
    peak_mib: int,
    headroom_mib: int,
    baseline: dict[str, object],
) -> dict[str, object]:
    from studio.app import create_app  # local import keeps strict probe independent

    backend = {
        "type": "http",
        "driver": "stable-audio",
        "enabled": True,
        "base_url": f"http://127.0.0.1:{port}",
        "token_file": str(root / "api-token"),
        "unit": unit,
        "device_uuid": device,
        "model": "medium",
        "model_repo": MODEL_REPO,
        "model_revision": SERVICE_REVISION,
        "request_timeout_seconds": 15,
        "service_max_duration": 30,
        "poll_interval_seconds": 0.2,
        "cancel_confirm_seconds": 15,
        "readiness_seconds": 30,
        "installation": "installed",
        "availability": "ready",
        "peak_vram_mib": peak_mib,
        "timeout_seconds": 180,
    }
    runtime_config: dict[str, object] = {
        "mode": "nvml",
        "device_uuid": device,
        "lock_path": str(root / "shared-gpu.lock"),
        "unit_scope": "user",
        "external_compute_policy": "shared",
        "idle_seconds": idle_seconds,
        "thermal_limit_c": 80,
        "thermal_release_c": 75,
        "stop_grace_seconds": 15,
        "recovery_grace_seconds": 10,
        "cancel_grace_seconds": 20,
        "warm_vram_headroom_mib": headroom_mib,
        "sample_interval_seconds": 1,
        "stale_sample_seconds": 6,
        "units": {"stable-audio": unit},
        "backends": {
            "stable-audio": {
                "unit": unit,
                "device_uuid": device,
                "endpoint": f"http://127.0.0.1:{port}",
                "lane": "gpu",
            }
        },
    }
    config = base_config()
    config["profiles"]["mock"]["backends"] = {"stable-audio": backend}
    config["profiles"]["mock"]["runtime"] = runtime_config
    config_path = write_config(root / "studio.yaml", config)
    app = create_app(data_dir=root / "data", config_path=config_path, profile="mock")
    core = app.state.container
    results: dict[str, object] = {
        "policy": "shared",
        "peak_vram_mib": peak_mib,
        "warm_vram_headroom_mib": headroom_mib,
        "admission_threshold_mib": peak_mib + headroom_mib,
        "idle_seconds": idle_seconds,
        "unit": unit,
        "service_revision": SERVICE_REVISION,
        "model_repo": MODEL_REPO,
    }
    _systemctl("daemon-reload")
    with TestClient(app) as api:
        adapter = core.adapters["stable-audio"]
        # Initial state: unit is stopped, shared mode is not blocked by the
        # seven external contexts.
        unit_before = _unit_state(unit)
        gpu = api.get("/v1/gpu", headers=OPERATOR)
        assert gpu.status_code == 200, gpu.text
        gpu_before = gpu.json()
        assert gpu_before["simulated"] is False
        assert gpu_before["state"] == "IDLE", gpu_before
        assert gpu_before["external_compute_count"] == baseline["compute_pids_count"], gpu_before
        assert unit_before["active"] is False
        results["initial"] = {
            "gpu": {k: gpu_before[k] for k in ("state", "external_compute_count", "free_mib", "temperature_c")},
            "unit": unit_before,
        }

        def submit(key: str, prompt: str, duration: float, seed: int, steps: int = 8) -> str:
            response = api.post(
                "/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": key},
                json={
                    "project_id": "demo",
                    "model": {"id": "stable-audio", "version": "1"},
                    "parameters": {
                        "prompt": prompt,
                        "duration": duration,
                        "seed": seed,
                        "steps": steps,
                        "ogg": False,
                    },
                },
            )
            assert response.status_code == 202, response.text
            return response.json()["id"]

        def job_document(job_id: str) -> dict[str, object]:
            response = api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
            assert response.status_code == 200, response.text
            return response.json()

        def wait_fence(job_id: str, timeout: float = 30) -> str:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                row = core.jobs.row(job_id)
                if row is not None and row["fence"]:
                    return str(row["fence"])
                doc = job_document(job_id)
                if doc["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
                    raise AssertionError(f"job reached terminal without fence: {doc}")
                time.sleep(0.05)
            raise TimeoutError("job did not receive a fence")

        def wait_terminal(job_id: str, timeout: float = 240) -> tuple[dict[str, object], float]:
            started = time.monotonic()
            while time.monotonic() - started < timeout:
                doc = job_document(job_id)
                if doc["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
                    return doc, time.monotonic() - started
                time.sleep(0.2)
            raise TimeoutError("job did not reach terminal")

        def wait_service_job(sid: str | None, predicate, timeout: float = 60) -> dict[str, object]:
            deadline = time.monotonic() + timeout
            last: dict[str, object] | None = None
            while time.monotonic() < deadline:
                if sid:
                    try:
                        last = _service_get(port, token, f"/jobs/{sid}")
                        if predicate(last):
                            return last
                    except Exception:
                        pass
                time.sleep(0.1)
            raise TimeoutError(f"service job condition not reached: {last}")

        # Cold job on the shared desktop with the seven external contexts.
        cold = submit("a16-shared-cold", PROMPT, 1.0, 309003)
        cold_fence = wait_fence(cold)
        cold_final, cold_elapsed = wait_terminal(cold)
        assert cold_final["state"] == "SUCCEEDED", cold_final
        assert cold_final["artifact_ids"], cold_final
        assert len(cold_final["artifact_ids"]) == 1
        asset_id = str(cold_final["artifact_ids"][0])
        content = api.get(f"/v1/assets/{asset_id}/content", headers=OPERATOR)
        assert content.status_code == 200, content.text
        with wave.open(io.BytesIO(content.content)) as wav:
            wav_info = {
                "channels": wav.getnchannels(),
                "sample_rate": wav.getframerate(),
                "frames": wav.getnframes(),
                "width": wav.getsampwidth(),
            }
            wav_frames = wav.readframes(wav.getnframes())
        assert wav_info == {"channels": 2, "sample_rate": 44100, "frames": 44100, "width": 2}, wav_info
        assert wav_frames and any(wav_frames)
        cold_sid = adapter._jobs.get(cold_fence)
        assert cold_sid
        cold_service = _service_get(port, token, f"/jobs/{cold_sid}")
        cold_artifact = cold_service["artifact"]
        assert cold_service["status"] == "succeeded"
        warm_gpu = api.get("/v1/gpu", headers=OPERATOR).json()
        cold_unit = _unit_state(unit)
        cold_nvml = _sample(device)
        assert warm_gpu["state"] == "RESIDENT_IDLE", warm_gpu
        assert warm_gpu["external_compute_count"] == baseline["compute_pids_count"], warm_gpu
        assert cold_unit["active"] is True
        assert cold_unit["cgroup_pids"]
        assert set(cold_nvml["compute_pids"]) - set(cold_unit["cgroup_pids"]) == set(baseline["compute_pids"])
        cold_pid = cold_unit["main_pid"]
        managed_context = sorted(set(cold_nvml["compute_pids"]) & set(cold_unit["cgroup_pids"]))
        assert managed_context and cold_pid in cold_unit["cgroup_pids"]
        results["cold_job"] = {
            "state": cold_final["state"],
            "artifact_count": len(cold_final["artifact_ids"]),
            "elapsed_seconds": round(cold_elapsed, 2),
            "wav": wav_info,
            "wav_bytes": len(content.content),
            "wav_sha256": hashlib.sha256(content.content).hexdigest(),
            "service_metrics": {
                key: cold_artifact[key]
                for key in (
                    "duration_seconds",
                    "model_load_seconds",
                    "model_load_peak_allocated_mib",
                    "inference_seconds",
                    "inference_peak_allocated_mib",
                    "inference_peak_reserved_mib",
                )
            },
            "gpu": {k: warm_gpu[k] for k in ("state", "external_compute_count", "free_mib", "temperature_c")},
            "unit": cold_unit,
            "nvml": cold_nvml,
            "managed_compute_pids": managed_context,
        }

        # Warm reuse of the same resident worker/model.
        warm = submit("a16-shared-warm", PROMPT, 1.0, 309004)
        warm_fence = wait_fence(warm)
        warm_final, warm_elapsed = wait_terminal(warm)
        assert warm_final["state"] == "SUCCEEDED", warm_final
        assert warm_final["artifact_ids"] and len(warm_final["artifact_ids"]) == 1
        warm_asset_id = str(warm_final["artifact_ids"][0])
        warm_content = api.get(f"/v1/assets/{warm_asset_id}/content", headers=OPERATOR)
        assert warm_content.status_code == 200, warm_content.text
        warm_wav = _validate_live_wav_bytes(warm_content.content)
        warm_sid = adapter._jobs.get(warm_fence)
        assert warm_sid
        warm_service = _service_get(port, token, f"/jobs/{warm_sid}")
        warm_artifact = warm_service["artifact"]
        warm_unit = _unit_state(unit)
        assert warm_unit["main_pid"] == cold_pid, (warm_unit, cold_pid)
        assert float(warm_artifact["model_load_seconds"]) == 0.0, warm_artifact
        warm_gpu = api.get("/v1/gpu", headers=OPERATOR).json()
        assert warm_gpu["state"] == "RESIDENT_IDLE", warm_gpu
        results["warm_job"] = {
            "state": warm_final["state"],
            "artifact_count": len(warm_final["artifact_ids"]),
            "elapsed_seconds": round(warm_elapsed, 2),
            "wav": warm_wav,
            "service_metrics": {
                key: warm_artifact[key]
                for key in (
                    "duration_seconds",
                    "model_load_seconds",
                    "model_load_peak_allocated_mib",
                    "inference_seconds",
                    "inference_peak_allocated_mib",
                    "inference_peak_reserved_mib",
                )
            },
            "same_main_pid": warm_unit["main_pid"] == cold_pid,
            "gpu": {k: warm_gpu[k] for k in ("state", "external_compute_count", "free_mib", "temperature_c")},
            "unit": warm_unit,
        }

        # Idle unload: no follow-up job; wait for the Runtime's idle deadline to
        # stop only this dedicated unit and verify the managed context disappears.
        idle_elapsed = _wait_for(
            lambda: _unit_active_raw(unit) in ("inactive", "failed")
            and not _unit_state(unit)["cgroup_pids"],
            timeout=idle_seconds + 20,
            interval=0.2,
        )
        idle_gpu = api.get("/v1/gpu", headers=OPERATOR).json()
        idle_nvml = _sample(device)
        idle_unit = _unit_state(unit)
        assert idle_gpu["state"] == "IDLE", idle_gpu
        assert idle_gpu["external_compute_count"] == baseline["compute_pids_count"], idle_gpu
        assert idle_unit["active"] is False and idle_unit["cgroup_pids"] == []
        assert set(idle_nvml["compute_pids"]) == set(baseline["compute_pids"])
        assert cold_pid not in idle_nvml["compute_pids"]
        results["idle_unload"] = {
            "elapsed_seconds": round(idle_elapsed, 2),
            "gpu": {k: idle_gpu[k] for k in ("state", "external_compute_count", "free_mib", "temperature_c")},
            "unit": idle_unit,
            "main_pid_gone_from_compute_contexts": cold_pid not in idle_nvml["compute_pids"],
            "nvml": idle_nvml,
        }

        # Cancellation during inference: use a longer generation so the cancel
        # arrives while the service is sampling, via the production REST cancel.
        cancel_job = submit("a16-shared-cancel", PROMPT, 15.0, 309005, steps=16)
        cancel_fence = wait_fence(cancel_job)
        cancel_started = time.monotonic()
        cancel_sid = None
        cancelled_during_sampling = False
        while time.monotonic() - cancel_started < 90:
            cancel_sid = adapter._jobs.get(cancel_fence) or cancel_sid
            if cancel_sid:
                try:
                    service_doc = _service_get(port, token, f"/jobs/{cancel_sid}")
                    if service_doc.get("status") == "running" and service_doc.get("stage") == "sampling":
                        cancelled_during_sampling = True
                        break
                except Exception:
                    pass
            time.sleep(0.1)
        else:
            raise TimeoutError("cancellation job did not reach sampling")
        cancel_response = api.post(f"/v1/jobs/{cancel_job}/cancel", headers=OPERATOR)
        assert cancel_response.status_code == 200, cancel_response.text
        cancel_final, cancel_elapsed = wait_terminal(cancel_job)
        assert cancel_final["state"] == "CANCELLED", cancel_final
        assert cancel_final["artifact_ids"] == []
        cancel_unit = _unit_state(unit)
        cancel_nvml = _sample(device)
        assert cancel_unit["active"] is False and cancel_unit["cgroup_pids"] == []
        assert set(cancel_nvml["compute_pids"]) == set(baseline["compute_pids"])
        results["cancel_job"] = {
            "final_state": cancel_final["state"],
            "artifact_count": len(cancel_final["artifact_ids"]),
            "cancelled_during_sampling": cancelled_during_sampling,
            "elapsed_seconds": round(cancel_elapsed, 2),
            "unit": cancel_unit,
            "nvml": cancel_nvml,
        }

        # Failure recovery: start a cold job, let the dedicated unit run, then
        # crash only that temporary unit.  Studio must settle FAILED with no
        # artifacts, stop/verify its unit and preserve all external PIDs.
        fail_job = submit("a16-shared-failure", PROMPT, 1.0, 309006)
        fail_fence = wait_fence(fail_job)
        fail_sid = None
        failed_deadline = time.monotonic() + 90
        fail_started = False
        while time.monotonic() < failed_deadline:
            fail_sid = adapter._jobs.get(fail_fence) or fail_sid
            state = _unit_state(unit)
            if state["active"] and state["cgroup_pids"] and fail_sid:
                try:
                    service_doc = _service_get(port, token, f"/jobs/{fail_sid}")
                    if service_doc.get("status") in ("queued", "running"):
                        fail_started = True
                        break
                except Exception:
                    pass
            time.sleep(0.1)
        if not fail_started:
            raise TimeoutError("failure job unit/service did not start")
        kill_result = _systemctl("kill", "--signal=SIGKILL", unit, timeout=15)
        assert kill_result.returncode == 0, kill_result.stderr
        fail_final, fail_elapsed = wait_terminal(fail_job, timeout=120)
        assert fail_final["state"] == "FAILED", fail_final
        assert fail_final["artifact_ids"] == []
        assert fail_final["error"]["code"] in ("UPSTREAM_ERROR", "WORKER_CRASH"), fail_final
        fail_unit = _unit_state(unit)
        fail_nvml = _sample(device)
        assert fail_unit["active"] is False and fail_unit["cgroup_pids"] == []
        assert set(fail_nvml["compute_pids"]) == set(baseline["compute_pids"])
        results["failure_job"] = {
            "final_state": fail_final["state"],
            "error_code": fail_final["error"]["code"],
            "artifact_count": len(fail_final["artifact_ids"]),
            "elapsed_seconds": round(fail_elapsed, 2),
            "unit": fail_unit,
            "nvml": fail_nvml,
        }

        # Existing services are not modified or stopped; final health/process
        # observations are compared with the pre-run snapshot.
        final_gpu = api.get("/v1/gpu", headers=OPERATOR).json()
        final_nvml = _sample(device)
        assert set(final_nvml["compute_pids"]) >= set(baseline["compute_pids"])
        assert final_gpu["external_compute_count"] == baseline["compute_pids_count"]
        results["final"] = {
            "gpu": {k: final_gpu[k] for k in ("state", "external_compute_count", "free_mib", "temperature_c")},
            "nvml": final_nvml,
            "unit": _unit_state(unit),
        }
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--service-source", type=Path, default=Path.home() / "Desktop/Agentworks/stablesound-service/services/stable-audio")
    parser.add_argument("--model-cache", type=Path, default=Path.home() / "Desktop/Agentworks/stablesound-service/models/stable-audio")
    parser.add_argument("--site-packages", type=Path, required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--device-uuid", default=None)
    parser.add_argument("--idle-seconds", type=int, default=5)
    parser.add_argument("--peak-vram-mib", type=int, default=10240)
    parser.add_argument("--headroom-mib", type=int, default=1024)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.device_uuid is None:
        raw = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], text=True
        ).splitlines()[0].strip()
        args.device_uuid = raw
    device = args.device_uuid
    token = uuid.uuid4().hex + uuid.uuid4().hex
    suffix = uuid.uuid4().hex[:10]
    unit = f"creation-a16-shared-{suffix}.service"
    port = _free_port()
    root = Path(tempfile.mkdtemp(prefix="a16-shared-", dir="/tmp/opencode"))
    unit_file: Path | None = None
    output: dict[str, object] = {}
    try:
        baseline = _sample(device)
        baseline["compute_pids"] = sorted(int(pid) for pid in baseline.get("compute_pids", []))
        if not baseline["compute_pids"]:
            raise RuntimeError("this A16 host precondition needs external GPU compute contexts")
        external_before = _existing_health()
        stable_pid_before = _process_pid_for_port(8320)
        comfy_pid_before = _process_pid_for_port(8188)
        output["baseline"] = {
            "nvml": baseline,
            "existing_services": external_before,
            "stable_sound_pid": stable_pid_before,
            "comfyui_pid": comfy_pid_before,
            "comfyui_unit_active": _unit_active_raw("comfyui.service"),
        }
        output["strict_probe"] = _strict_real_check(device, root, args.peak_vram_mib)
        output["shared_recheck_probe"] = _shared_recheck_check(device, root, args.peak_vram_mib)
        output["real_allocation_recheck"] = _real_allocation_recheck(
            device=device,
            root=root,
            site_packages=args.site_packages,
            python=args.python,
            peak_mib=args.peak_vram_mib,
            headroom_mib=args.headroom_mib,
            allocation_mib=12288,
        )
        unit_file = _prepare_service(
            root=root,
            service_source=args.service_source,
            cache=args.model_cache,
            site_packages=args.site_packages,
            python=args.python,
            unit=unit,
            port=port,
            token=token,
            device=device,
        )
        unit_files = [unit_file]
        cleanup_units = [unit]
        switch_suffix = uuid.uuid4().hex[:10]
        switch_unit_a = f"creation-a16-switch-a-{switch_suffix}.service"
        switch_unit_b = f"creation-a16-switch-b-{switch_suffix}.service"
        switch_port_a = _free_port()
        switch_port_b = _free_port()
        switch_root_a = root / "switch-service-a"
        switch_root_b = root / "switch-service-b"
        switch_token_a = uuid.uuid4().hex + uuid.uuid4().hex
        switch_token_b = uuid.uuid4().hex + uuid.uuid4().hex
        for switch_root, switch_unit, switch_port, switch_token in (
            (switch_root_a, switch_unit_a, switch_port_a, switch_token_a),
            (switch_root_b, switch_unit_b, switch_port_b, switch_token_b),
        ):
            unit_files.append(
                _prepare_service(
                    root=switch_root,
                    service_source=args.service_source,
                    cache=args.model_cache,
                    site_packages=args.site_packages,
                    python=args.python,
                    unit=switch_unit,
                    port=switch_port,
                    token=switch_token,
                    device=device,
                )
            )
            cleanup_units.append(switch_unit)
        _systemctl("daemon-reload")
        output["real_shared"] = _run_real_shared_acceptance(
            device=device,
            root=root,
            unit=unit,
            port=port,
            token=token,
            idle_seconds=args.idle_seconds,
            peak_mib=args.peak_vram_mib,
            headroom_mib=args.headroom_mib,
            baseline=baseline,
        )
        output["profile_switch"] = _run_profile_switch_acceptance(
            device=device,
            root=root / "switch-run",
            service_root_a=switch_root_a,
            service_root_b=switch_root_b,
            unit_a=switch_unit_a,
            unit_b=switch_unit_b,
            port_a=switch_port_a,
            port_b=switch_port_b,
            token_a=switch_token_a,
            token_b=switch_token_b,
            peak_mib=args.peak_vram_mib,
            headroom_mib=args.headroom_mib,
            baseline=baseline,
        )
        external_after = _existing_health()
        after_nvml = _sample(device)
        output["after"] = {
            "nvml": after_nvml,
            "existing_services": external_after,
            "stable_sound_pid": _process_pid_for_port(8320),
            "comfyui_pid": _process_pid_for_port(8188),
            "comfyui_unit_active": _unit_active_raw("comfyui.service"),
            "baseline_compute_pids_preserved": set(baseline["compute_pids"])
            <= set(after_nvml["compute_pids"]),
            "stable_sound_health_unchanged": external_before.get("stable_sound")
            == external_after.get("stable_sound"),
            "comfyui_health_ok": (
                external_before.get("comfyui", {}).get("status") == 200
                and external_after.get("comfyui", {}).get("status") == 200
            ),
            "comfyui_version_unchanged": (
                external_before.get("comfyui", {}).get("comfyui_version")
                == external_after.get("comfyui", {}).get("comfyui_version")
            ),
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(output, indent=2, sort_keys=True), encoding="utf-8")
        assert output["after"]["stable_sound_pid"] == stable_pid_before
        assert output["after"]["comfyui_pid"] == comfy_pid_before
        assert output["after"]["comfyui_unit_active"] == output["baseline"]["comfyui_unit_active"]
        assert output["after"]["stable_sound_health_unchanged"]
        assert output["after"]["comfyui_health_ok"]
        assert output["after"]["comfyui_version_unchanged"]
        assert output["after"]["baseline_compute_pids_preserved"]
        print(json.dumps(output, indent=2, sort_keys=True))
    finally:
        cleanup_units_local = locals().get("cleanup_units", [unit])
        unit_files_local = locals().get("unit_files", [])
        for cleanup_unit in cleanup_units_local:
            with contextlib.suppress(Exception):
                _systemctl("stop", cleanup_unit, timeout=20)
        for unit_file in unit_files_local:
            with contextlib.suppress(Exception):
                unit_file.unlink()
        with contextlib.suppress(Exception):
            _systemctl("daemon-reload", timeout=20)
        for cleanup_unit in cleanup_units_local:
            with contextlib.suppress(Exception):
                _systemctl("reset-failed", cleanup_unit, timeout=20)
        # Keep the evidence output; remove the disposable service service/data
        # root.  The external site-packages copy is supplied by the operator.
        with contextlib.suppress(Exception):
            shutil.rmtree(root, ignore_errors=True)


def _process_pid_for_port(port: int) -> int | None:
    import re

    result = subprocess.run(
        ["ss", "-ltnpH", f"sport = :{port}"],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    match = re.search(r"pid=(\d+)", result.stdout)
    return int(match.group(1)) if match else None


if __name__ == "__main__":
    main()
