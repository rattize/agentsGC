"""A16-D02 native Stable Audio real-hardware acceptance driver.

Runs the real Studio application + managed Runtime + unmodified pinned Stable
Sound service on a dedicated temporary user systemd unit, a dedicated token and
loopback port, an isolated temporary store, and a read-only cache mirror made
by content copies (never hardlinks).  Existing Stable Sound and ComfyUI are
neither started nor modified; external GPU processes are never signalled.

Usage from the repository root with the repository virtualenv:

    PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B \
      audit/a16-d02/verify_native_hardware.py \
      --root /var/tmp/a16-d02-accept \
      --python /var/tmp/a16-d02-accept/venv/bin/python \
      --cache-source ../stablesound-service/models/stable-audio \
      --output audit/a16-d02/hardware_acceptance_2026-12-27.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import yaml

from studio.app import create_app
from studio.core.config import token_digest
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import NvidiaSmiObserver, Sample
from studio.runtime.runtime import AdmissionWithdrawn, RuntimeService
from studio.runtime.units import FakeUnitController, SystemdUnitController, UnitError

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_REVISION = "d4d3579395a8ac0df4ab13b5b1d7138ce7290f81"
MODEL_REPO = "stabilityai/stable-audio-3-medium"
IMPLEMENTATION_REVISION = "4007b6f2987bcb760626c2b4ae3e3541753984e9"
OPENAPI_COMPACT_SHA256 = (
    "4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db"
)
PROMPT_COLD = "  A short bright electronic chime, clean single note  "
PROMPT_WARM = "\tA warm hardware acceptance bell, clean single note\n"
PROMPT_NORMALIZED_COLD = PROMPT_COLD.strip()
PROMPT_NORMALIZED_WARM = PROMPT_WARM.strip()
EXPECTED_SERVICE_MAX_DURATION = 12.0
PEAK_VRAM_MIB = 10240
HEADROOM_MIB = 1024
IDLE_SECONDS = 6
REQUIRED_MODEL_FILES = (
    "model_config.json",
    "model.safetensors",
    "t5gemma-b-b-ul2/config.json",
    "t5gemma-b-b-ul2/model.safetensors",
    "t5gemma-b-b-ul2/tokenizer.json",
    "t5gemma-b-b-ul2/tokenizer_config.json",
)
SOURCE_FILES = ("api.py", "jobs.py", "inference.py", "pyproject.toml", "uv.lock")
FORBIDDEN_PORTS = (8320, 8321, 8188)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _free_port() -> int:
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in FORBIDDEN_PORTS:
            return port


def _listener_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def _systemctl(*args: str, timeout: float = 40.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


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


def _sample(device: str) -> dict[str, object]:
    sample = NvidiaSmiObserver(device).sample()
    if sample is None or not sample.complete:
        raise RuntimeError("NVML sample unavailable or incomplete")
    return _safe_sample(sample)


def _unit_state(unit: str) -> dict[str, object]:
    controller = SystemdUnitController(unit)
    try:
        active = bool(controller.is_active())
    except UnitError:
        active = True
    try:
        pids = sorted(int(pid) for pid in controller.cgroup_pids())
    except UnitError:
        pids = []
    return {"active": active, "cgroup_pids": pids, "main_pid": controller.main_pid()}


def _service_get(port: int, token: str, path: str) -> dict[str, object]:
    response = httpx.get(
        f"http://127.0.0.1:{port}{path}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
        trust_env=False,
    )
    response.raise_for_status()
    return response.json()


def _service_job_count(service_root: Path) -> int:
    db = service_root / "artifacts" / "audio" / "jobs.sqlite3"
    if not db.exists():
        return 0
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = connection.execute("SELECT count(*) FROM jobs").fetchone()
        return int(row[0]) if row else 0
    finally:
        connection.close()


def _prepare_cache_mirror(source_cache: Path, mirror: Path) -> dict[str, object]:
    snapshot = (
        source_cache
        / "models--stabilityai--stable-audio-3-medium"
        / "snapshots"
        / SERVICE_REVISION
    )
    source_meta: dict[str, dict[str, object]] = {}
    source_hashes: dict[str, str] = {}
    for relative in REQUIRED_MODEL_FILES:
        source = snapshot / relative
        assert source.exists(), f"missing cached file {relative}"
        stat = source.stat()
        link = source.lstat()
        source_meta[relative] = {
            "inode": stat.st_ino,
            "mode": stat.st_mode & 0o777,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "lstat_inode": link.st_ino,
            "lstat_mode": link.st_mode & 0o777,
            "is_symlink": source.is_symlink(),
        }
        source_hashes[relative] = _sha256(source)

    target_snapshot = (
        mirror
        / "models--stabilityai--stable-audio-3-medium"
        / "snapshots"
        / SERVICE_REVISION
    )
    mirror_hashes: dict[str, str] = {}
    inode_distinct: dict[str, bool] = {}
    for relative in REQUIRED_MODEL_FILES:
        source = snapshot / relative
        target = target_snapshot / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # copy2 follows symlinks by default: a real content copy with a new
        # inode, never a hardlink to the original cache.
        shutil.copy2(source, target, follow_symlinks=True)
        mirror_hashes[relative] = _sha256(target)
        inode_distinct[relative] = (
            not os.path.samefile(source, target)
            and source.stat().st_ino != target.stat().st_ino
        )
    for directory, _, files in os.walk(mirror):
        for name in files:
            os.chmod(os.path.join(directory, name), 0o444)
        os.chmod(directory, 0o555)
    # stata of original cache after the copy/chmod must be unchanged.
    after_meta = {}
    for relative in REQUIRED_MODEL_FILES:
        stat = (snapshot / relative).stat()
        link = (snapshot / relative).lstat()
        after_meta[relative] = {
            "inode": stat.st_ino,
            "mode": stat.st_mode & 0o777,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "lstat_inode": link.st_ino,
            "lstat_mode": link.st_mode & 0o777,
            "is_symlink": (snapshot / relative).is_symlink(),
        }
    assert after_meta == source_meta, "source cache metadata changed during mirror copy"
    assert all(inode_distinct.values()), inode_distinct
    assert mirror_hashes == source_hashes, "mirror content hash mismatch"
    return {
        "files": list(REQUIRED_MODEL_FILES),
        "source_hashes_sha256": source_hashes,
        "mirror_hashes_match": mirror_hashes == source_hashes,
        "inode_distinct": all(inode_distinct.values()),
        "mirror_read_only": True,
        "source_meta_before": source_meta,
    }


def _verify_cache_unchanged(
    source_cache: Path, mirror_info: dict[str, object]
) -> dict[str, object]:
    snapshot = (
        source_cache
        / "models--stabilityai--stable-audio-3-medium"
        / "snapshots"
        / SERVICE_REVISION
    )
    after_meta = {}
    after_hashes = {}
    for relative in REQUIRED_MODEL_FILES:
        stat = (snapshot / relative).stat()
        link = (snapshot / relative).lstat()
        after_meta[relative] = {
            "inode": stat.st_ino,
            "mode": stat.st_mode & 0o777,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "lstat_inode": link.st_ino,
            "lstat_mode": link.st_mode & 0o777,
            "is_symlink": (snapshot / relative).is_symlink(),
        }
        after_hashes[relative] = _sha256(snapshot / relative)
    return {
        "metadata_unchanged": after_meta
        == mirror_info["source_meta_before"],
        "hashes_unchanged": after_hashes
        == mirror_info["source_hashes_sha256"],
    }


def _prepare_unit(
    *,
    unit: str,
    service_dir: Path,
    service_root: Path,
    token_file: Path,
    cache_mirror: Path,
    python: str,
    port: int,
    device: str,
) -> Path:
    env = {
        "PYTHONPATH": str(service_dir),
        "SA3_ROOT": str(service_root),
        "SA3_PORT": str(port),
        "SA3_API_TOKEN_FILE": str(token_file),
        "SA3_SWAGGER_DIR": str(service_dir / "swagger"),
        "SA3_DEFAULT_MODEL": "medium",
        "SA3_MAX_DURATION": "12",
        "SA3_IDLE_SECONDS": "300",
        "HF_HUB_CACHE": str(cache_mirror),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTORCH_NVML_BASED_CUDA_CHECK": "1",
        "CUDA_VISIBLE_DEVICES": device,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    environment = "".join(
        f'Environment="{key}={value}"\n' for key, value in env.items()
    )
    manager = Path(f"/run/user/{os.getuid()}/systemd/user")
    manager.mkdir(parents=True, exist_ok=True)
    unit_path = manager / unit
    unit_path.write_text(
        f"""[Unit]
Description=Creation Studio A16-D02 disposable dedicated Stable Audio
[Service]
Type=simple
WorkingDirectory={service_dir}
ExecStart={python} -B -m uvicorn api:app --host 127.0.0.1 --port {port} --workers 1 --no-proxy-headers --limit-concurrency 32 --timeout-graceful-shutdown 5
{environment}KillMode=control-group
Restart=no
TimeoutStopSec=15
RuntimeMaxSec=900
""",
        encoding="utf-8",
    )
    return unit_path


def _studio_config(
    *,
    root: Path,
    backend_port: int,
    service_token_file: Path,
    unit: str,
    device: str,
    studio_operator_token: str,
    peak_vram_mib: int,
) -> dict[str, object]:
    endpoint = f"http://127.0.0.1:{backend_port}"
    backend = {
        "type": "http",
        "driver": "stable-audio",
        "protocol": "native",
        "enabled": True,
        "base_url": endpoint,
        "token_file": str(service_token_file),
        "unit": unit,
        "device_uuid": device,
        "model": "medium",
        "model_repo": MODEL_REPO,
        "model_revision": SERVICE_REVISION,
        "implementation_revision": IMPLEMENTATION_REVISION,
        "request_timeout_seconds": 15,
        "service_max_duration": 30,
        "poll_interval_seconds": 0.2,
        "cancel_confirm_seconds": 20,
        "readiness_seconds": 60,
        "installation": "installed",
        "availability": "ready",
        "peak_vram_mib": peak_vram_mib,
        "timeout_seconds": 180,
    }
    runtime_config = {
        "mode": "nvml",
        "device_uuid": device,
        "lock_path": str(root / "shared-gpu.lock"),
        "unit_scope": "user",
        "external_compute_policy": "shared",
        "idle_seconds": IDLE_SECONDS,
        "thermal_limit_c": 80,
        "thermal_release_c": 75,
        "stop_grace_seconds": 15,
        "recovery_grace_seconds": 10,
        "cancel_grace_seconds": 20,
        "warm_vram_headroom_mib": HEADROOM_MIB,
        "sample_interval_seconds": 1,
        "stale_sample_seconds": 6,
        "units": {"stable-audio": unit},
        "backends": {
            "stable-audio": {
                "unit": unit,
                "device_uuid": device,
                "endpoint": endpoint,
                "lane": "gpu",
            }
        },
    }
    return {
        "profile": "managed",
        "allowed_hosts": ["127.0.0.1", "localhost"],
        "projects": [{"id": "demo", "name": "Demo Project"}],
        "auth": {
            "session_ttl_seconds": 43200,
            "cookie_secure": False,
            "login_per_minute": 1000,
            "allowed_origins": [
                "http://127.0.0.1:8765",
                "http://localhost:8765",
            ],
            "principals": [
                {
                    "id": "operator",
                    "role": "operator",
                    "scopes": [
                        "read",
                        "generate",
                        "asset:write",
                        "asset:delete",
                        "session",
                    ],
                    "token_sha256": token_digest(studio_operator_token),
                    "projects": ["demo"],
                }
            ],
        },
        "limits": {
            "queue_total": 128,
            "queue_per_principal": 64,
            "generate_per_minute": 300,
            "import_per_minute": 100,
            "json_body_bytes": 65536,
            "upload_bytes": 268435456,
            "gpu_wait_seconds": 1800,
            "max_artifacts": 8,
            "max_job_bytes": 536870912,
            "store_bytes": 53687091200,
            "reserve_bytes": 2147483648,
        },
        "backends": {"stable-audio": backend},
        "runtime": runtime_config,
    }


class McpClient:
    """Minimal newline-delimited JSON-RPC client for the real stdio MCP."""

    def __init__(self, base_url: str, token_path: Path, *, timeout: float = 30.0) -> None:
        env = os.environ.copy()
        env.update(
            {
                "CREATION_API_BASE": base_url,
                "CREATION_TOKEN_FILE": str(token_path),
                "CREATION_TOKEN_PATH": str(token_path),
                "CREATION_API_TOKEN_FILE": str(token_path),
                "PYTHONUNBUFFERED": "1",
                "UV_OFFLINE": "1",
            }
        )
        self.process = subprocess.Popen(
            ["uv", "run", "--offline", "--project", str(REPO_ROOT / "mcp"), "creation-mcp"],
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.timeout = timeout
        self._next = 0
        self._stdout: list[str] = []
        self._stderr: list[str] = []
        self._stdout_lock = threading.Lock()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            with self._stdout_lock:
                self._stdout.append(line)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self._stderr.append(line)

    def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next += 1
        request_id = self._next
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            with self._stdout_lock:
                lines = list(self._stdout)
                for index, line in enumerate(lines):
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if payload.get("id") == request_id:
                        del self._stdout[: index + 1]
                        if "error" in payload:
                            raise AssertionError("MCP JSON-RPC error")
                        return payload.get("result") or {}
            if self.process.poll() is not None:
                break
            time.sleep(0.02)
        raise AssertionError(f"MCP did not answer {method!r}; rc={self.process.poll()}")

    def initialize(self) -> None:
        self._request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "a16-d02-hardware", "version": "1"},
            },
        )
        assert self.process.stdin is not None
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        self.process.stdin.flush()

    @staticmethod
    def as_data(result: dict[str, Any]) -> Any:
        if isinstance(result.get("structuredContent"), (dict, list)):
            return result["structuredContent"]
        for item in result.get("content") or ():
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    return json.loads(item["text"])
                except (TypeError, ValueError):
                    return item["text"]
        return result

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._request("tools/call", {"name": name, "arguments": arguments})

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()


def _error_code(result: dict[str, Any]) -> str | None:
    if isinstance(result, dict):
        if isinstance(result.get("code"), str):
            return result["code"]
        error = result.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"]
    return None


def _strict_probe(device: str, root: Path, peak_mib: int) -> dict[str, object]:
    async def run() -> dict[str, object]:
        unit = FakeUnitController("a16-d02-strict-fake.service")
        adapter = FakeAdapter()
        runtime = RuntimeService(
            {
                "mode": "nvml",
                "device_uuid": device,
                "lock_path": str(root / "strict-gpu.lock"),
                "unit": unit.name,
                "external_compute_policy": "strict",
                "idle_seconds": 60,
                "warm_vram_headroom_mib": HEADROOM_MIB,
                "stop_grace_seconds": 15,
                "recovery_grace_seconds": 10,
                "sample_interval_seconds": 1,
            },
            {"mock": adapter},
            observer=NvidiaSmiObserver(device),
            units=unit,
            auto_monitor=False,
        )
        await runtime.start()
        try:
            unit.start_calls = 0
            unit.stop_calls = []
            status = await runtime.status()
            plan = fake_plan(peak_vram_mib=peak_mib, fence="a16-d02-strict-probe")
            reason = await runtime.admit(plan)
            fault = None
            try:
                await runtime.execute(plan, lambda _p: asyncio.sleep(0))
            except AdmissionWithdrawn as exc:
                fault = {"code": exc.code, "wait_reason": exc.wait_reason}
            assert status["state"] == "BLOCKED_EXTERNAL", status
            assert reason == "gpu_external", reason
            assert fault is not None and fault["wait_reason"] == "gpu_external", fault
            assert unit.start_calls == 0 and unit.stop_calls == []
            assert adapter.load_calls == [] and adapter.run_calls == []
            return {
                "state": status["state"],
                "external_compute_count": status["external_compute_count"],
                "free_mib": status["free_mib"],
                "admit_reason": reason,
                "execute_fault": fault,
                "unit_start_calls": unit.start_calls,
                "unit_stop_calls": unit.stop_calls,
                "adapter_load_calls": len(adapter.load_calls),
                "adapter_run_calls": len(adapter.run_calls),
            }
        finally:
            await runtime.close()

    return asyncio.run(run())


def _run_shared_acceptance(
    *,
    root: Path,
    service_dir: Path,
    service_root: Path,
    port: int,
    service_token: str,
    unit: str,
    device: str,
    studio_operator_token: str,
    studio_token_file: Path,
    baseline_nvml: dict[str, object],
) -> dict[str, object]:
    studio_port = _free_port()
    config = _studio_config(
        root=root,
        backend_port=port,
        service_token_file=service_root.parent / "service-token",
        unit=unit,
        device=device,
        studio_operator_token=studio_operator_token,
        peak_vram_mib=PEAK_VRAM_MIB,
    )
    config_path = root / "studio-shared.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    data_dir = root / "studio-data"
    app = create_app(data_dir=data_dir, config_path=config_path, profile="managed")
    container = app.state.container
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=studio_port,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Studio API did not start"
    base_url = f"http://127.0.0.1:{studio_port}"
    rest = httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {studio_operator_token}"},
        timeout=30,
        trust_env=False,
    )
    results: dict[str, object] = {
        "policy": "shared",
        "peak_vram_mib": PEAK_VRAM_MIB,
        "warm_vram_headroom_mib": HEADROOM_MIB,
        "admission_threshold_mib": PEAK_VRAM_MIB + HEADROOM_MIB,
        "idle_seconds": IDLE_SECONDS,
        "service_max_duration_configured": EXPECTED_SERVICE_MAX_DURATION,
        "unit": unit,
        "service_revision": SERVICE_REVISION,
        "model_repo": MODEL_REPO,
        "implementation_revision": IMPLEMENTATION_REVISION,
        "openapi_compact_sha256": OPENAPI_COMPACT_SHA256,
    }
    adapters = container.adapters
    adapter = adapters["stable-audio"]
    _systemctl("daemon-reload")

    def job_doc(job_id: str) -> dict[str, object]:
        response = rest.get(f"/v1/jobs/{job_id}")
        assert response.status_code == 200, response.status_code
        return response.json()

    service_ids: dict[str, str] = {}

    def capture_service_id(job_id: str) -> None:
        if job_id in service_ids:
            return
        row = container.jobs.row(job_id)
        if row is not None and row["fence"]:
            sid = adapter._jobs.get(str(row["fence"]))
            if sid:
                service_ids[job_id] = str(sid)

    def wait_terminal(job_id: str, timeout: float = 240.0) -> tuple[dict[str, object], float]:
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            capture_service_id(job_id)
            document = job_doc(job_id)
            if document["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
                capture_service_id(job_id)
                return document, time.monotonic() - started
            time.sleep(0.2)
        raise TimeoutError("job did not reach terminal state")

    def submit_rest(
        key: str,
        prompt: str,
        *,
        duration: float,
        seed: int,
        steps: int = 8,
    ):
        return rest.post(
            "/v1/jobs",
            headers={"Idempotency-Key": key},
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

    def service_job_for(job_id: str) -> str:
        if job_id in service_ids:
            return service_ids[job_id]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            capture_service_id(job_id)
            if job_id in service_ids:
                return service_ids[job_id]
            document = job_doc(job_id)
            if document["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
                raise AssertionError("terminal job has no service job id")
            time.sleep(0.05)
        raise TimeoutError("service job id not observed")

    def wait_service(job_id: str, predicate, timeout: float = 120.0) -> dict[str, object] | None:
        started = time.monotonic()
        last = None
        while time.monotonic() - started < timeout:
            try:
                row = container.jobs.row(job_id)
                if row is not None and row["fence"]:
                    service_sid = adapter._jobs.get(str(row["fence"]))
                    if service_sid:
                        last = _service_get(port, service_token, f"/jobs/{service_sid}")
                        if predicate(last):
                            return last
            except Exception:
                pass
            time.sleep(0.1)
        return last

    mcp: McpClient | None = None
    try:
        # Initial Studio observations with the unit stopped.
        unit_before = _unit_state(unit)
        assert unit_before["active"] is False, unit_before
        gpu_response = rest.get("/v1/gpu")
        assert gpu_response.status_code == 200, gpu_response.status_code
        gpu_initial = gpu_response.json()
        assert gpu_initial["simulated"] is False, gpu_initial
        assert gpu_initial["external_compute_count"] == baseline_nvml["compute_pids_count"]
        results["initial"] = {
            "gpu": {
                k: gpu_initial[k]
                for k in ("state", "external_compute_count", "free_mib", "temperature_c")
            },
            "unit": unit_before,
        }

        # Cold REST generation.
        cold_submit = submit_rest(
            "a16-d02-cold-rest",
            PROMPT_COLD,
            duration=1.0,
            seed=309003,
        )
        assert cold_submit.status_code == 202, cold_submit.text
        cold_job_id = cold_submit.json()["id"]
        cold_final, cold_elapsed = wait_terminal(cold_job_id)
        assert cold_final["state"] == "SUCCEEDED", cold_final
        assert len(cold_final["artifact_ids"]) == 1, cold_final
        cold_asset_id = str(cold_final["artifact_ids"][0])
        cold_asset_response = rest.get(f"/v1/assets/{cold_asset_id}")
        assert cold_asset_response.status_code == 200, cold_asset_response.status_code
        cold_asset = cold_asset_response.json()
        assert cold_asset["prompt"] == PROMPT_NORMALIZED_COLD
        assert cold_asset["parameters"]["prompt"] == PROMPT_NORMALIZED_COLD
        assert cold_asset["seed"] == 309003
        assert cold_asset["parameters"]["seed"] == 309003
        assert cold_asset["model_revision"] == SERVICE_REVISION
        cold_content = rest.get(f"/v1/assets/{cold_asset_id}/content")
        assert cold_content.status_code == 200, cold_content.status_code
        with wave.open(io.BytesIO(cold_content.content)) as wav:
            cold_wav = {
                "channels": wav.getnchannels(),
                "sample_width": wav.getsampwidth(),
                "sample_rate": wav.getframerate(),
                "frames": wav.getnframes(),
                "duration_seconds": round(wav.getnframes() / wav.getframerate(), 3),
            }
            cold_pcm = wav.readframes(wav.getnframes())
        assert cold_wav["sample_width"] == 2 and cold_wav["channels"] in (1, 2)
        assert cold_wav["sample_rate"] == 44100 and cold_wav["frames"] == 44100
        assert cold_pcm and any(cold_pcm)
        cold_sha = hashlib.sha256(cold_content.content).hexdigest()
        cold_inspection = rest.get(f"/v1/assets/{cold_asset_id}/inspection")
        assert cold_inspection.status_code == 200, cold_inspection.status_code
        cold_meta = cold_inspection.json()["metadata"]
        assert cold_meta["sha256"] == cold_sha
        assert cold_meta["digest_source"] == "local_sha256"
        assert cold_meta["upstream_sha256_verified"] is False
        assert cold_meta["bytes"] == len(cold_content.content)

        cold_sid = service_job_for(cold_job_id)
        cold_service = _service_get(port, service_token, f"/jobs/{cold_sid}")
        assert cold_service["status"] == "succeeded", cold_service["status"]
        cold_service_artifact = cold_service["artifact"]
        assert cold_service_artifact["parameters"]["prompt"] == PROMPT_NORMALIZED_COLD
        assert cold_service_artifact["parameters"]["seed"] == 309003
        assert cold_service_artifact["implementation_revision"] == IMPLEMENTATION_REVISION
        assert cold_service_artifact["model_revision"] == SERVICE_REVISION
        cold_unit = _unit_state(unit)
        assert cold_unit["active"] is True and cold_unit["cgroup_pids"], cold_unit
        cold_nvml = _sample(device)
        managed_context = sorted(
            set(cold_nvml["compute_pids"]) & set(cold_unit["cgroup_pids"])
        )
        assert managed_context, (cold_nvml, cold_unit)
        assert set(baseline_nvml["compute_pids"]) <= set(cold_nvml["compute_pids"])
        cold_gpu = rest.get("/v1/gpu").json()
        results["cold_job"] = {
            "state": cold_final["state"],
            "artifact_count": len(cold_final["artifact_ids"]),
            "elapsed_seconds": round(cold_elapsed, 2),
            "wav": cold_wav,
            "wav_bytes": len(cold_content.content),
            "wav_sha256": cold_sha,
            "prompt_normalized": True,
            "seed": cold_asset["seed"],
            "provenance": {
                "digest_source": cold_meta["digest_source"],
                "upstream_sha256_verified": cold_meta["upstream_sha256_verified"],
                "sha256": cold_meta["sha256"],
            },
            "service_metrics": {
                key: cold_service_artifact[key]
                for key in (
                    "duration_seconds",
                    "model_load_seconds",
                    "model_load_peak_allocated_mib",
                    "inference_seconds",
                    "inference_peak_allocated_mib",
                    "inference_peak_reserved_mib",
                )
            },
            "unit": {
                "active": cold_unit["active"],
                "cgroup_pids_count": len(cold_unit["cgroup_pids"]),
                "main_pid": cold_unit["main_pid"],
            },
            "nvml": {
                "free_mib": cold_nvml["free_mib"],
                "temperature_c": cold_nvml["temperature_c"],
                "compute_pids_count": cold_nvml["compute_pids_count"],
                "managed_context_count": len(managed_context),
            },
            "gpu": {
                k: cold_gpu[k]
                for k in ("state", "external_compute_count", "free_mib", "temperature_c")
            },
        }
        cold_main_pid = cold_unit["main_pid"]
        assert cold_main_pid is not None

        # Public limit from the real /models catalogue: 12 seconds.
        rest_model_response = rest.get("/v1/models/stable-audio/1")
        assert rest_model_response.status_code == 200, rest_model_response.status_code
        rest_model = rest_model_response.json()
        rest_duration = rest_model["input_schema"]["properties"]["duration"]
        assert rest_duration["maximum"] == EXPECTED_SERVICE_MAX_DURATION, rest_duration
        assert rest_duration["default"] == 10.0, rest_duration
        service_models = _service_get(port, service_token, "/models")
        medium = next(
            entry for entry in service_models["models"] if entry["id"] == "medium"
        )
        assert medium["service_max_duration"] == 12
        assert service_models["implementation_revision"] == IMPLEMENTATION_REVISION
        assert medium["cached"] is True
        service_health = _service_get(port, service_token, "/health")
        assert service_health["status"] == "ok"
        assert service_health["cuda_available"] is True
        service_jobs_before_limit = _service_job_count(service_root)

        # Over-limit rejection on REST.
        rest_over = submit_rest(
            "a16-d02-rest-over-12",
            "over limit REST",
            duration=13.0,
            seed=1,
        )
        assert rest_over.status_code == 422, rest_over.text
        assert rest_over.json()["code"] == "INVALID_INPUT"
        assert _service_job_count(service_root) == service_jobs_before_limit

        # Real stdio MCP session for limits, warm generation and inspection.
        mcp = McpClient(base_url, studio_token_file)
        mcp.initialize()
        mcp_model_result = mcp.call_tool(
            "get_model", {"model_id": "stable-audio", "version": "1"}
        )
        assert mcp_model_result.get("isError") is not True, mcp_model_result
        mcp_model = McpClient.as_data(mcp_model_result)
        assert mcp_model == rest_model, (mcp_model, rest_model)
        mcp_duration = mcp_model["input_schema"]["properties"]["duration"]
        assert mcp_duration["maximum"] == EXPECTED_SERVICE_MAX_DURATION
        mcp_over = mcp.call_tool(
            "submit_job",
            {
                "project_id": "demo",
                "model": {"id": "stable-audio", "version": "1"},
                "parameters": {
                    "prompt": "over limit MCP",
                    "duration": 13.0,
                    "seed": 1,
                    "steps": 8,
                    "ogg": False,
                },
                "idempotency_key": "a16-d02-mcp-over-12",
            },
        )
        assert mcp_over.get("isError") is True, mcp_over
        assert _error_code(McpClient.as_data(mcp_over)) == "INVALID_INPUT"
        assert _service_job_count(service_root) == service_jobs_before_limit

        results["public_limits"] = {
            "service_models_service_max_duration": medium["service_max_duration"],
            "rest_duration": {
                "maximum": rest_duration["maximum"],
                "default": rest_duration["default"],
            },
            "mcp_duration": {
                "maximum": mcp_duration["maximum"],
                "default": mcp_duration["default"],
            },
            "rest_over_limit": {
                "status": rest_over.status_code,
                "code": rest_over.json()["code"],
            },
            "mcp_over_limit": {
                "is_error": mcp_over.get("isError") is True,
                "code": _error_code(McpClient.as_data(mcp_over)),
            },
            "service_jobs_unchanged_after_over_limit": True,
        }

        # Warm reuse via real stdio MCP.
        mcp_submit = mcp.call_tool(
            "submit_job",
            {
                "project_id": "demo",
                "model": {"id": "stable-audio", "version": "1"},
                "parameters": {
                    "prompt": PROMPT_WARM,
                    "duration": 1.0,
                    "seed": 309004,
                    "steps": 8,
                    "ogg": False,
                },
                "idempotency_key": "a16-d02-warm-mcp",
            },
        )
        assert mcp_submit.get("isError") is not True, mcp_submit
        warm_job = McpClient.as_data(mcp_submit)
        warm_id = str(warm_job["id"])
        started = time.monotonic()
        mcp_final: dict[str, object] = {}
        while time.monotonic() - started < 240:
            capture_service_id(warm_id)
            result = mcp.call_tool("get_job", {"job_id": warm_id})
            assert result.get("isError") is not True, result
            mcp_final = McpClient.as_data(result)
            if mcp_final["state"] in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            ):
                break
            time.sleep(0.2)
        assert mcp_final["state"] == "SUCCEEDED", mcp_final
        assert len(mcp_final["artifact_ids"]) == 1, mcp_final
        warm_asset_id = str(mcp_final["artifact_ids"][0])
        mcp_asset_result = mcp.call_tool("get_asset", {"asset_id": warm_asset_id})
        assert mcp_asset_result.get("isError") is not True, mcp_asset_result
        mcp_asset = McpClient.as_data(mcp_asset_result)
        assert mcp_asset["prompt"] == PROMPT_NORMALIZED_WARM
        assert mcp_asset["parameters"]["prompt"] == PROMPT_NORMALIZED_WARM
        assert mcp_asset["seed"] == 309004
        assert mcp_asset["parameters"]["seed"] == 309004
        assert mcp_asset["model_revision"] == SERVICE_REVISION
        mcp_inspection_result = mcp.call_tool(
            "inspect_asset", {"asset_id": warm_asset_id}
        )
        assert mcp_inspection_result.get("isError") is not True, mcp_inspection_result
        mcp_inspection = McpClient.as_data(mcp_inspection_result)
        mcp_meta = mcp_inspection["metadata"]
        assert mcp_meta["digest_source"] == "local_sha256"
        assert mcp_meta["upstream_sha256_verified"] is False
        warm_rest_asset = rest.get(f"/v1/assets/{warm_asset_id}")
        assert warm_rest_asset.status_code == 200
        warm_content = rest.get(f"/v1/assets/{warm_asset_id}/content")
        assert warm_content.status_code == 200
        warm_sha = hashlib.sha256(warm_content.content).hexdigest()
        assert mcp_meta["sha256"] == warm_sha
        warm_sid = service_job_for(warm_id)
        warm_service = _service_get(port, service_token, f"/jobs/{warm_sid}")
        warm_service_artifact = warm_service["artifact"]
        assert float(warm_service_artifact["model_load_seconds"]) == 0.0
        warm_unit = _unit_state(unit)
        assert warm_unit["active"] is True
        assert warm_unit["main_pid"] == cold_main_pid, (warm_unit, cold_main_pid)
        warm_nvml = _sample(device)
        assert set(baseline_nvml["compute_pids"]) <= set(warm_nvml["compute_pids"])
        warm_gpu = rest.get("/v1/gpu").json()
        results["warm_mcp_job"] = {
            "state": mcp_final["state"],
            "artifact_count": len(mcp_final["artifact_ids"]),
            "seed": mcp_asset["seed"],
            "prompt_normalized": True,
            "wav_sha256": warm_sha,
            "wav_bytes": len(warm_content.content),
            "provenance": {
                "digest_source": mcp_meta["digest_source"],
                "upstream_sha256_verified": mcp_meta["upstream_sha256_verified"],
                "sha256": mcp_meta["sha256"],
            },
            "service_metrics": {
                key: warm_service_artifact[key]
                for key in (
                    "duration_seconds",
                    "model_load_seconds",
                    "model_load_peak_allocated_mib",
                    "inference_seconds",
                    "inference_peak_allocated_mib",
                    "inference_peak_reserved_mib",
                )
            },
            "same_worker_pid": warm_unit["main_pid"] == cold_main_pid,
            "unit": {
                "active": warm_unit["active"],
                "cgroup_pids_count": len(warm_unit["cgroup_pids"]),
                "main_pid": warm_unit["main_pid"],
            },
            "nvml": {
                "free_mib": warm_nvml["free_mib"],
                "temperature_c": warm_nvml["temperature_c"],
                "compute_pids_count": warm_nvml["compute_pids_count"],
            },
            "gpu": {
                k: warm_gpu[k]
                for k in ("state", "external_compute_count", "free_mib", "temperature_c")
            },
        }

        # Idle unload after the warm job.
        idle_started = time.monotonic()
        idle_state: dict[str, object] = {}
        while time.monotonic() - idle_started < 90:
            idle_state = _unit_state(unit)
            if idle_state["active"] is False and not idle_state["cgroup_pids"]:
                break
            time.sleep(0.5)
        idle_elapsed = time.monotonic() - idle_started
        assert idle_state["active"] is False and idle_state["cgroup_pids"] == []
        idle_nvml = _sample(device)
        managed_after_idle = sorted(
            set(idle_nvml["compute_pids"]) & set(cold_unit["cgroup_pids"])
        )
        assert managed_after_idle == []
        assert set(baseline_nvml["compute_pids"]) <= set(idle_nvml["compute_pids"])
        idle_gpu = rest.get("/v1/gpu").json()
        results["idle_unload"] = {
            "elapsed_seconds": round(idle_elapsed, 2),
            "unit": {
                "active": idle_state["active"],
                "cgroup_pids_count": len(idle_state["cgroup_pids"]),
                "main_pid": idle_state["main_pid"],
            },
            "nvml": {
                "free_mib": idle_nvml["free_mib"],
                "temperature_c": idle_nvml["temperature_c"],
                "compute_pids_count": idle_nvml["compute_pids_count"],
                "managed_context_count": 0,
            },
            "gpu": {
                k: idle_gpu[k]
                for k in ("state", "external_compute_count", "free_mib", "temperature_c")
            },
        }

        # Cancellation while the dedicated service is sampling.
        cancel_submit = submit_rest(
            "a16-d02-cancel",
            "A long hardware acceptance phrase for cancellation",
            duration=10.0,
            seed=309005,
            steps=16,
        )
        assert cancel_submit.status_code == 202, cancel_submit.text
        cancel_job_id = cancel_submit.json()["id"]
        sampling = wait_service(
            cancel_job_id,
            lambda doc: doc.get("status") == "running"
            and doc.get("stage") == "sampling"
            and int(doc.get("completed_steps", 0)) >= 1,
            timeout=120,
        )
        assert sampling is not None, "service did not reach sampling"
        cancel_started = time.monotonic()
        cancel_response = rest.post(f"/v1/jobs/{cancel_job_id}/cancel")
        assert cancel_response.status_code in (200, 202), cancel_response.status_code
        cancel_final, _ = wait_terminal(cancel_job_id, timeout=90)
        cancel_elapsed = time.monotonic() - cancel_started
        assert cancel_final["state"] == "CANCELLED", cancel_final
        assert cancel_final["artifact_ids"] == []
        cancel_unit = _unit_state(unit)
        assert cancel_unit["active"] is False and cancel_unit["cgroup_pids"] == [], cancel_unit
        cancel_nvml = _sample(device)
        cancel_managed = sorted(
            set(cancel_nvml["compute_pids"]) & set(cold_unit["cgroup_pids"])
        )
        assert cancel_managed == []
        assert set(baseline_nvml["compute_pids"]) <= set(cancel_nvml["compute_pids"])
        cancel_gpu = rest.get("/v1/gpu").json()
        results["cancellation"] = {
            "state": cancel_final["state"],
            "artifact_count": 0,
            "elapsed_seconds": round(cancel_elapsed, 2),
            "unit": {
                "active": cancel_unit["active"],
                "cgroup_pids_count": len(cancel_unit["cgroup_pids"]),
                "main_pid": cancel_unit["main_pid"],
            },
            "nvml": {
                "free_mib": cancel_nvml["free_mib"],
                "temperature_c": cancel_nvml["temperature_c"],
                "compute_pids_count": cancel_nvml["compute_pids_count"],
                "managed_context_count": 0,
            },
            "gpu": {
                k: cancel_gpu[k]
                for k in ("state", "external_compute_count", "free_mib", "temperature_c")
            },
        }

        # Failure recovery: SIGKILL only the disposable dedicated unit while its
        # service job is sampling, then confirm cleanup and a successful next job.
        fail_submit = submit_rest(
            "a16-d02-failure",
            "A long hardware acceptance phrase for failure recovery",
            duration=8.0,
            seed=309006,
            steps=16,
        )
        assert fail_submit.status_code == 202, fail_submit.text
        fail_job_id = fail_submit.json()["id"]
        fail_sampling = wait_service(
            fail_job_id,
            lambda doc: doc.get("status") == "running"
            and doc.get("stage") == "sampling"
            and int(doc.get("completed_steps", 0)) >= 1,
            timeout=120,
        )
        assert fail_sampling is not None, "service did not reach sampling for failure"
        kill_result = _systemctl("kill", "--signal=SIGKILL", unit, timeout=15)
        assert kill_result.returncode == 0, kill_result.stderr
        fail_final, fail_elapsed = wait_terminal(fail_job_id, timeout=90)
        assert fail_final["state"] == "FAILED", fail_final
        assert fail_final["artifact_ids"] == []
        assert fail_final["error"]["code"] in ("UPSTREAM_ERROR", "UPSTREAM_UNKNOWN"), fail_final
        time.sleep(1.0)
        fail_unit = _unit_state(unit)
        assert fail_unit["active"] is False and fail_unit["cgroup_pids"] == [], fail_unit
        fail_nvml = _sample(device)
        fail_managed = sorted(
            set(fail_nvml["compute_pids"]) & set(cold_unit["cgroup_pids"])
        )
        assert fail_managed == []
        assert set(baseline_nvml["compute_pids"]) <= set(fail_nvml["compute_pids"])
        fail_gpu = rest.get("/v1/gpu").json()
        assert fail_gpu["state"] != "QUARANTINED", fail_gpu
        results["failure"] = {
            "state": fail_final["state"],
            "error_code": fail_final["error"]["code"],
            "artifact_count": 0,
            "elapsed_seconds": round(fail_elapsed, 2),
            "unit": {
                "active": fail_unit["active"],
                "cgroup_pids_count": len(fail_unit["cgroup_pids"]),
                "main_pid": fail_unit["main_pid"],
            },
            "nvml": {
                "free_mib": fail_nvml["free_mib"],
                "temperature_c": fail_nvml["temperature_c"],
                "compute_pids_count": fail_nvml["compute_pids_count"],
                "managed_context_count": 0,
            },
            "gpu": {
                k: fail_gpu[k]
                for k in ("state", "external_compute_count", "free_mib", "temperature_c")
            },
        }

        recovery_submit = submit_rest(
            "a16-d02-recovery",
            "A short recovery chime, clean single note",
            duration=1.0,
            seed=309007,
        )
        assert recovery_submit.status_code == 202, recovery_submit.text
        recovery_job_id = recovery_submit.json()["id"]
        recovery_final, recovery_elapsed = wait_terminal(recovery_job_id)
        assert recovery_final["state"] == "SUCCEEDED", recovery_final
        assert len(recovery_final["artifact_ids"]) == 1
        recovery_asset_id = str(recovery_final["artifact_ids"][0])
        recovery_content = rest.get(f"/v1/assets/{recovery_asset_id}/content")
        assert recovery_content.status_code == 200
        with wave.open(io.BytesIO(recovery_content.content)) as wav:
            recovery_wav = {
                "channels": wav.getnchannels(),
                "sample_width": wav.getsampwidth(),
                "sample_rate": wav.getframerate(),
                "frames": wav.getnframes(),
            }
        assert recovery_wav["sample_width"] == 2 and recovery_wav["frames"] == 44100
        recovery_unit = _unit_state(unit)
        assert recovery_unit["active"] is True and recovery_unit["cgroup_pids"]
        recovery_nvml = _sample(device)
        recovery_managed = sorted(
            set(recovery_nvml["compute_pids"]) & set(recovery_unit["cgroup_pids"])
        )
        assert recovery_managed
        assert set(baseline_nvml["compute_pids"]) <= set(recovery_nvml["compute_pids"])
        results["recovery"] = {
            "state": recovery_final["state"],
            "artifact_count": 1,
            "elapsed_seconds": round(recovery_elapsed, 2),
            "wav": recovery_wav,
            "wav_sha256": hashlib.sha256(recovery_content.content).hexdigest(),
            "unit": {
                "active": recovery_unit["active"],
                "cgroup_pids_count": len(recovery_unit["cgroup_pids"]),
                "main_pid": recovery_unit["main_pid"],
            },
            "nvml": {
                "free_mib": recovery_nvml["free_mib"],
                "temperature_c": recovery_nvml["temperature_c"],
                "compute_pids_count": recovery_nvml["compute_pids_count"],
                "managed_context_count": len(recovery_managed),
            },
        }
    finally:
        if mcp is not None:
            mcp.close()
        rest.close()
        server.should_exit = True
        thread.join(timeout=30)
    return results


def _cleanup_unit(unit: str, unit_file: Path | None, port: int) -> dict[str, object]:
    if unit_file is not None:
        _systemctl("stop", unit, timeout=20)
        _systemctl("kill", "--signal=SIGKILL", unit, timeout=10)
        try:
            unit_file.unlink()
        except FileNotFoundError:
            pass
        _systemctl("daemon-reload", timeout=20)
        _systemctl("reset-failed", unit, timeout=20)
    state = _unit_state(unit)
    return {
        "unit_active": state["active"],
        "cgroup_empty": state["cgroup_pids"] == [],
        "unit_file_removed": unit_file is None or not unit_file.exists(),
        "service_port_listener_open": _listener_open(port),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument(
        "--service-dir",
        type=Path,
        default=None,
        help="pinned unmodified service source copy under --root",
    )
    parser.add_argument(
        "--cache-source",
        type=Path,
        default=Path.home()
        / "Desktop/Agentworks/stablesound-service/models/stable-audio",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device-uuid", default=None)
    args = parser.parse_args()
    root = args.root
    service_dir = args.service_dir or (root / "service")
    if args.device_uuid is None:
        raw = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], text=True
        ).splitlines()[0].strip()
        args.device_uuid = raw
    device = args.device_uuid
    # Source hashes must match the pinned external repository exactly.
    external_service = (
        Path.home()
        / "Desktop/Agentworks/stablesound-service/services/stable-audio"
    )
    source_hashes = {}
    for name in SOURCE_FILES:
        source = external_service / name
        copy = service_dir / name
        source_hash = _sha256(source)
        copy_hash = _sha256(copy)
        assert source_hash == copy_hash, f"service source hash mismatch: {name}"
        source_hashes[name] = copy_hash

    baseline_nvml = _sample(device)
    baseline_nvml["compute_pids"] = sorted(
        int(pid) for pid in baseline_nvml.get("compute_pids", [])
    )
    if len(baseline_nvml["compute_pids"]) == 0:
        raise RuntimeError("no external GPU compute context present for coexistence checks")
    existing_listeners_before = {
        str(port): _listener_open(port) for port in FORBIDDEN_PORTS
    }
    assert not any(existing_listeners_before.values()), existing_listeners_before

    suffix = uuid.uuid4().hex[:10]
    unit = f"creation-a16-d02-{suffix}.service"
    port = _free_port()
    service_token = uuid.uuid4().hex + uuid.uuid4().hex
    studio_operator_token = uuid.uuid4().hex + uuid.uuid4().hex
    token_file = root / "service-token"
    token_file.write_text(service_token, encoding="utf-8")
    token_file.chmod(0o600)
    studio_token_file = root / "studio-token"
    studio_token_file.write_text(studio_operator_token, encoding="utf-8")
    studio_token_file.chmod(0o600)
    service_root = root / "service-root"
    (service_root / "artifacts" / "audio").mkdir(parents=True, exist_ok=True)
    (service_root / "inputs").mkdir(parents=True, exist_ok=True)
    mirror = root / "cache-mirror"
    unit_file: Path | None = None
    output: dict[str, object] = {
        "date": "2026-12-27",
        "result": "RUNNING",
        "source_revision": "90d1df244e613a47acd01950eac78fb506695f72",
        "service_version": "0.1.0",
        "source_hashes": source_hashes,
        "openapi_compact_sha256": OPENAPI_COMPACT_SHA256,
        "implementation_revision": IMPLEMENTATION_REVISION,
        "model_repo": MODEL_REPO,
        "model_revision": SERVICE_REVISION,
        "baseline": {
            "nvml": baseline_nvml,
            "existing_listeners": existing_listeners_before,
        },
    }
    try:
        mirror_info = _prepare_cache_mirror(args.cache_source, mirror)
        output["cache_mirror"] = mirror_info
        unit_file = _prepare_unit(
            unit=unit,
            service_dir=service_dir,
            service_root=service_root,
            token_file=token_file,
            cache_mirror=mirror,
            python=args.python,
            port=port,
            device=device,
        )
        _systemctl("daemon-reload")
        output["strict_probe"] = _strict_probe(device, root, PEAK_VRAM_MIB)
        output["shared_acceptance"] = _run_shared_acceptance(
            root=root,
            service_dir=service_dir,
            service_root=service_root,
            port=port,
            service_token=service_token,
            unit=unit,
            device=device,
            studio_operator_token=studio_operator_token,
            studio_token_file=studio_token_file,
            baseline_nvml=baseline_nvml,
        )
        cleanup = _cleanup_unit(unit, unit_file, port)
        unit_file = None
        final_nvml = _sample(device)
        final_nvml["compute_pids"] = sorted(
            int(pid) for pid in final_nvml.get("compute_pids", [])
        )
        assert cleanup["unit_active"] is False
        assert cleanup["cgroup_empty"] is True
        assert cleanup["unit_file_removed"] is True
        assert cleanup["service_port_listener_open"] is False
        assert set(baseline_nvml["compute_pids"]) <= set(final_nvml["compute_pids"])
        cache_after = _verify_cache_unchanged(args.cache_source, mirror_info)
        assert cache_after == {"metadata_unchanged": True, "hashes_unchanged": True}
        existing_listeners_after = {
            str(p): _listener_open(p) for p in FORBIDDEN_PORTS
        }
        assert existing_listeners_after == existing_listeners_before
        output["cleanup"] = cleanup
        output["cache_after"] = cache_after
        output["final"] = {
            "nvml": {
                "free_mib": final_nvml["free_mib"],
                "temperature_c": final_nvml["temperature_c"],
                "compute_pids_count": final_nvml["compute_pids_count"],
            },
            "external_compute_pids_preserved": set(
                baseline_nvml["compute_pids"]
            )
            <= set(final_nvml["compute_pids"]),
            "existing_listeners": existing_listeners_after,
        }
        output["result"] = "PASS"
    except BaseException as exc:
        output["result"] = "FAIL"
        output["error_type"] = type(exc).__name__
        cleanup = _cleanup_unit(unit, unit_file, port)
        output["cleanup_on_failure"] = cleanup
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(output, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        raise
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(output, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print("A16-D02 HARDWARE ACCEPTANCE PASS")


if __name__ == "__main__":
    main()
