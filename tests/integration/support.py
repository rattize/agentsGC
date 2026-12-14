"""Shared helpers for the integration and end-to-end suites.

Nothing here imports another role's test package: the fixtures, parsers and
configuration builders are self-contained so the integration suite can run
against a freshly integrated worktree without depending on the Core, Runtime or
Backends test directories.
"""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import struct
import time
import uuid
import wave
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from studio.app import create_app
from studio.contracts.runtime import Emit, Plan, Progress, Result, RuntimeFault
from studio.core.config import FIXTURE_TOKENS, token_digest

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = REPO_ROOT / "contracts"

OPERATOR = {"Authorization": f"Bearer {FIXTURE_TOKENS['operator']}"}
AGENT = {"Authorization": f"Bearer {FIXTURE_TOKENS['bot']}"}

DEFAULT_MODELS: list[dict[str, Any]] = [
    {"id": "mock-image"},
    {"id": "mock-audio"},
    {"id": "mock-mesh"},
    {"id": "mock-voxel"},
]

GPU_IMAGE_MODELS: list[dict[str, Any]] = [
    {"id": "mock-image", "lane": "gpu", "peak_vram_mib": 1024},
]

PUBLIC_WAIT_REASONS = frozenset(
    {"gpu_offline", "gpu_external", "gpu_thermal", "gpu_quarantined", "gpu_memory"}
)

#: Every JSON response kind in ``contracts/openapi.yaml``.  The contract tests
#: assert that each one is exercised by at least one live response.
RESPONSE_KINDS = frozenset(
    {
        "Error",
        "Session",
        "ProjectPage",
        "ModelPage",
        "Model",
        "BackendPage",
        "Gpu",
        "Job",
        "JobPage",
        "Asset",
        "AssetPage",
        "Inspection",
    }
)


# ---------------------------------------------------------------------------
# Contract validation
# ---------------------------------------------------------------------------
def types_schema() -> dict[str, Any]:
    return json.loads((CONTRACTS / "schemas" / "types.json").read_text(encoding="utf-8"))


def contract_validator(name: str) -> Draft202012Validator:
    schema = types_schema()
    if name not in schema["$defs"]:
        raise KeyError(f"unknown contract definition {name!r}")
    selected = dict(schema)
    selected["$ref"] = f"#/$defs/{name}"
    return Draft202012Validator(selected, format_checker=FormatChecker())


def assert_contract(name: str, value: object) -> None:
    contract_validator(name).validate(value)


def assert_error(response, *, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert_contract("Error", body)
    assert body["code"] == code
    assert body["request_id"]
    return body


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def _principal(principal_id: str, role: str, scopes: Sequence[str], projects: Sequence[str],
               digest: str | None = None) -> dict[str, Any]:
    return {
        "id": principal_id,
        "role": role,
        "scopes": list(scopes),
        "token_sha256": digest or token_digest(FIXTURE_TOKENS[principal_id]),
        "projects": list(projects),
    }


def base_config(
    *,
    models: Sequence[Mapping[str, Any]] | None = None,
    limits: Mapping[str, int] | None = None,
    runtime: Mapping[str, Any] | None = None,
    allowed_origins: Sequence[str] = (),
    backend_enabled: bool = True,
    principals: Sequence[Mapping[str, Any]] | None = None,
    projects: Sequence[Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Return a complete mock-profile configuration document.

    The limits are deliberately generous so a test that is not about admission
    control cannot trip over the production defaults.  Tests that exercise the
    limits pass an explicit override.
    """
    if projects is None:
        projects = [
            {"id": "demo", "name": "Demo Project"},
            {"id": "lab", "name": "Agent Lab"},
        ]
    if principals is None:
        principals = [
            _principal(
                "operator",
                "operator",
                ["read", "generate", "asset:write", "asset:delete", "session"],
                ["demo", "lab"],
            ),
            _principal(
                "bot",
                "agent",
                ["read", "generate", "asset:write"],
                ["demo"],
            ),
        ]
    if models is None:
        models = DEFAULT_MODELS
    limit_values = {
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
    }
    limit_values.update(dict(limits or {}))
    runtime_values = {
        "mode": "fake",
        "simulated": True,
        "device_uuid": "fake-gpu-0000",
        "idle_seconds": 60,
        "total_mib": 24576,
        "free_mib": 24000,
        "temperature_c": 50,
    }
    runtime_values.update(dict(runtime or {}))
    backend: dict[str, Any] = {
        "type": "mock",
        "models": [dict(model) for model in models],
    }
    if not backend_enabled:
        backend["enabled"] = False
    return {
        "projects": [dict(project) for project in projects],
        "auth": {
            "session_ttl_seconds": 43200,
            "cookie_secure": False,
            "login_per_minute": 1000,
            "allowed_origins": list(allowed_origins),
            "principals": [dict(principal) for principal in principals],
        },
        "limits": limit_values,
        "profiles": {
            "mock": {
                "backends": {"mock": backend},
                "runtime": runtime_values,
            },
            "fake-api": {
                "backends": {},
                "runtime": runtime_values,
            },
        },
    }


def write_config(path: Path, config: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(dict(config), sort_keys=False), encoding="utf-8")
    return path


@contextmanager
def running_app(
    tmp_path: Path,
    *,
    config: Mapping[str, Any] | None = None,
    config_path: Path | None = None,
    data_dir: Path | None = None,
    profile: str = "mock",
) -> Iterator[tuple[TestClient, Any]]:
    """Start the real application against a fresh data directory."""
    config_path = config_path or (tmp_path / "studio.yaml")
    if config is not None or not config_path.exists():
        write_config(config_path, config or base_config())
    data_dir = data_dir or (tmp_path / "data")
    app = create_app(data_dir=data_dir, config_path=config_path, profile=profile)
    with TestClient(app) as client:
        yield client, app.state.container


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def submit(
    client: TestClient,
    headers: Mapping[str, str],
    key: str,
    *,
    model: str = "mock-image",
    version: str = "1",
    project_id: str = "demo",
    prompt: str = "checkerboard",
    seed: int = 12,
    simulate: str = "ok",
    priority: str = "normal",
    input_asset_ids: Sequence[str] = (),
):
    body: dict[str, Any] = {
        "project_id": project_id,
        "model": {"id": model, "version": version},
        "parameters": {"prompt": prompt, "seed": seed, "simulate": simulate},
        "priority": priority,
    }
    if input_asset_ids:
        body["input_asset_ids"] = list(input_asset_ids)
    return client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": key},
        json=body,
    )


def submit_ok(
    client: TestClient,
    headers: Mapping[str, str],
    key: str,
    **kwargs: Any,
) -> dict[str, Any]:
    response = submit(client, headers, key, **kwargs)
    assert response.status_code == 202, response.text
    job = response.json()
    assert_contract("Job", job)
    assert response.headers["Location"] == f"/v1/jobs/{job['id']}"
    return job


def get_job(client: TestClient, headers: Mapping[str, str], job_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/jobs/{job_id}", headers=headers)
    assert response.status_code == 200, response.text
    job = response.json()
    assert_contract("Job", job)
    return job


def wait_job(
    client: TestClient,
    headers: Mapping[str, str],
    job_id: str,
    states: Sequence[str],
    *,
    timeout: float = 20.0,
    interval: float = 0.01,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = get_job(client, headers, job_id)
        if last["state"] in states:
            return last
        time.sleep(interval)
    raise AssertionError(f"job {job_id} did not reach {states}; last={last}")


def wait_terminal(
    client: TestClient, headers: Mapping[str, str], job_id: str, *, timeout: float = 20.0
) -> dict[str, Any]:
    return wait_job(
        client,
        headers,
        job_id,
        ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"),
        timeout=timeout,
    )


def run_job(
    client: TestClient,
    headers: Mapping[str, str],
    key: str,
    **kwargs: Any,
) -> dict[str, Any]:
    job = submit_ok(client, headers, key, **kwargs)
    return wait_terminal(client, headers, job["id"])


def import_asset(
    client: TestClient,
    headers: Mapping[str, str],
    key: str,
    data: bytes,
    *,
    filename: str = "upload.png",
    project_id: str = "demo",
):
    return client.post(
        "/v1/assets",
        params={"project_id": project_id, "filename": filename},
        headers={**headers, "Idempotency-Key": key},
        content=data,
        # ``content=`` makes httpx default to no content type; the API accepts
        # that and detects the format from the bytes.
    )


def get_asset(client: TestClient, headers: Mapping[str, str], asset_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/assets/{asset_id}", headers=headers)
    assert response.status_code == 200, response.text
    asset = response.json()
    assert_contract("Asset", asset)
    return asset


def download(
    client: TestClient,
    headers: Mapping[str, str],
    asset_id: str,
    *,
    range_header: str | None = None,
    download: bool = False,
):
    headers = dict(headers)
    if range_header is not None:
        headers["Range"] = range_header
    return client.get(
        f"/v1/assets/{asset_id}/content",
        headers=headers,
        params={"download": "true"} if download else None,
    )


def inspection(client: TestClient, headers: Mapping[str, str], asset_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/assets/{asset_id}/inspection", headers=headers)
    assert response.status_code == 200, response.text
    document = response.json()
    assert_contract("Inspection", document)
    return document


# ---------------------------------------------------------------------------
# Independent parsers (no studio.backends imports)
# ---------------------------------------------------------------------------
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def parse_png(data: bytes) -> dict[str, int]:
    assert data[:8] == PNG_SIGNATURE
    position = 8
    chunks: list[tuple[bytes, bytes]] = []
    while position + 12 <= len(data):
        (length,) = struct.unpack(">I", data[position : position + 4])
        tag = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        (crc,) = struct.unpack(">I", data[position + 8 + length : position + 12 + length])
        assert zlib.crc32(tag + body) & 0xFFFFFFFF == crc, f"bad CRC for {tag!r}"
        chunks.append((tag, body))
        position += 12 + length
    assert position == len(data), "trailing PNG bytes"
    assert chunks and chunks[0][0] == b"IHDR"
    assert chunks[-1][0] == b"IEND"
    width, height, depth, color, compression, filtering, interlace = struct.unpack(
        ">IIBBBBB", chunks[0][1][:13]
    )
    assert width > 0 and height > 0
    assert compression == 0 and filtering == 0 and interlace in (0, 1)
    return {
        "width": width,
        "height": height,
        "bit_depth": depth,
        "color_type": color,
    }


def parse_wav(data: bytes) -> dict[str, Any]:
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    import io

    with wave.open(io.BytesIO(data), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
        raw = handle.readframes(frames)
    assert rate > 0 and channels > 0 and sample_width > 0
    assert len(raw) == frames * channels * sample_width
    return {
        "frames": frames,
        "sample_rate": rate,
        "channels": channels,
        "sample_width": sample_width,
        "duration_seconds": frames / rate,
    }


def parse_glb(data: bytes) -> dict[str, Any]:
    assert len(data) >= 20
    magic, version, total = struct.unpack("<4sII", data[:12])
    assert magic == b"glTF"
    assert version == 2
    assert total == len(data), (total, len(data))
    (json_length,) = struct.unpack("<I", data[12:16])
    assert data[16:20] == b"JSON"
    document = json.loads(data[20 : 20 + json_length].decode("utf-8"))
    assert isinstance(document, dict)
    position = 20 + json_length
    binary_length = 0
    if position < len(data):
        (binary_length,) = struct.unpack("<I", data[position : position + 4])
        assert data[position + 4 : position + 8] == b"BIN\x00"
        assert position + 8 + binary_length <= len(data)
    for key in ("buffers", "images"):
        for entry in document.get(key) or ():
            assert "uri" not in entry, f"external reference in {key}"
    primitives = sum(
        len(mesh.get("primitives") or ()) for mesh in document.get("meshes") or ()
    )
    accessors = document.get("accessors") or []
    return {
        "primitives": primitives,
        "vertices": int(accessors[0]["count"]) if accessors else 0,
        "binary_bytes": binary_length,
        "document": document,
    }


def parse_voxel(data: bytes) -> dict[str, Any]:
    document = json.loads(data)
    assert_contract("Voxel", document)
    dimensions = [int(value) for value in document["dimensions"]]
    palette = len(document["palette"])
    seen: set[tuple[int, int, int]] = set()
    for cell in document["cells"]:
        x, y, z, index = (int(value) for value in cell)
        assert 0 <= x < dimensions[0]
        assert 0 <= y < dimensions[1]
        assert 0 <= z < dimensions[2]
        assert 0 <= index < palette
        coordinate = (x, y, z)
        assert coordinate not in seen, "duplicate voxel cell"
        seen.add(coordinate)
    return {
        "dimensions": dimensions,
        "occupied": len(seen),
        "voxel_size": float(document["voxel_size"]),
        "representation": document["representation"],
        "document": document,
    }


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Direct database / storage helpers (restart and recovery scenarios only)
# ---------------------------------------------------------------------------
def db_path(data_dir: Path) -> Path:
    return data_dir / "studio.db"


def seed_job_row(
    data_dir: Path,
    *,
    state: str,
    fence: str | None,
    slot_id: str | None = None,
    lane: str = "cpu",
    job_id: str | None = None,
    model_id: str = "mock-image",
    modality: str = "image",
    project_id: str = "demo",
    principal_id: str = "operator",
) -> str:
    """Insert one job row directly; only used by restart/recovery scenarios."""
    job_id = job_id or str(uuid.uuid4())
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    connection = sqlite3.connect(db_path(data_dir))
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        accept_seq = int(
            connection.execute("SELECT COALESCE(MAX(accept_seq), 0) FROM jobs").fetchone()[0]
        ) + 1
        connection.execute(
            "INSERT INTO jobs(id, project_id, principal_id, accept_seq, model_id,"
            " model_version, model_digest, model_json, backend_id, modality, mock,"
            " lane, state, priority, priority_rank, revision, wait_reason,"
            " progress_json, error_json, parameters_json, request_json, input_count,"
            " fence, timeout_seconds, wait_deadline_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, '1', ?, '{}', 'mock', ?, 1, ?, ?, 'normal', 1,"
            " 0, NULL, ?, NULL, ?, '{}', 0, ?, 60, NULL, ?, ?)",
            (
                job_id,
                project_id,
                principal_id,
                accept_seq,
                model_id,
                "0" * 64,
                modality,
                lane,
                state,
                json.dumps({"stage": "queued", "percent": None}),
                json.dumps({"prompt": "seeded", "seed": 1}),
                fence,
                now,
                now,
            ),
        )
        if slot_id is not None:
            connection.execute(
                "UPDATE slots SET job_id = ?, fence = ? WHERE slot_id = ?",
                (job_id, fence, slot_id),
            )
        connection.commit()
    finally:
        connection.close()
    return job_id


def seed_slot(data_dir: Path, slot_id: str, job_id: str, fence: str) -> None:
    connection = sqlite3.connect(db_path(data_dir))
    try:
        connection.execute(
            "UPDATE slots SET job_id = ?, fence = ? WHERE slot_id = ?",
            (job_id, fence, slot_id),
        )
        connection.commit()
    finally:
        connection.close()


def seed_object(data_dir: Path, name: str | None = None, data: bytes = b"orphan") -> Path:
    """Place a file that no asset row references (simulated crash output)."""
    name = name or str(uuid.uuid4())
    target = data_dir / "objects" / name[:2] / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def seed_staging(data_dir: Path, fence: str, data: bytes = b"partial") -> Path:
    directory = data_dir / "staging" / fence
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "partial.bin").write_bytes(data)
    return directory


def query_one(data_dir: Path, sql: str, parameters: Sequence[object] = ()) -> Any:
    connection = sqlite3.connect(db_path(data_dir))
    try:
        row = connection.execute(sql, tuple(parameters)).fetchone()
        return None if row is None else row[0]
    finally:
        connection.close()


def objects_files(data_dir: Path) -> list[Path]:
    root = data_dir / "objects"
    if not root.exists():
        return []
    return [path for path in root.rglob("*") if path.is_file()]


def staging_dirs(data_dir: Path) -> list[Path]:
    root = data_dir / "staging"
    if not root.exists():
        return []
    return [path for path in root.iterdir() if path.is_dir()]


# ---------------------------------------------------------------------------
# Network guard (A17)
# ---------------------------------------------------------------------------
@contextmanager
def network_disabled() -> Iterator[None]:
    """Fail loudly if any code opens an outbound socket."""

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create = socket.create_connection

    def blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network access attempted during a standard test")

    socket.socket.connect = blocked  # type: ignore[assignment]
    socket.socket.connect_ex = blocked  # type: ignore[assignment]
    socket.create_connection = blocked  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect = original_connect  # type: ignore[assignment]
        socket.socket.connect_ex = original_connect_ex  # type: ignore[assignment]
        socket.create_connection = original_create  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Scripted runtime for barrier states the real mock cannot hold
# ---------------------------------------------------------------------------
class ScriptedRuntime:
    """Minimal ``Runtime`` protocol implementation with a controllable barrier.

    Only the cancellation-barrier tests use it: the real Runtime is used for
    every normal flow.  ``hold_at`` is ``LOADING`` or ``RUNNING``.
    """

    def __init__(self, *, hold_at: str = "LOADING", lane: str = "cpu") -> None:
        import threading

        self.hold_at = hold_at
        self.lane = lane
        self.loading = threading.Event()
        self.entered: dict[str, Any] = {}
        self.cancel_calls: list[str] = []
        self.finish_calls: list[tuple[str, bool]] = []
        self._cancelled: set[str] = set()
        self._release: dict[str, Any] = {}

    def _event(self, store: dict[str, Any], key: str):
        import asyncio

        event = store.get(key)
        if event is None:
            event = asyncio.Event()
            store[key] = event
        return event

    async def start(self) -> None:
        return None

    async def status(self) -> Mapping[str, object]:
        return {
            "state": "IDLE",
            "simulated": True,
            "device_uuid": "fake-gpu-0000",
            "total_mib": 24576,
            "free_mib": 24000,
            "temperature_c": 50,
            "external_compute_count": 0,
            "observed_at": None,
            "active_job_id": None,
            "reason": None,
        }

    async def admit(self, plan: Plan) -> str | None:
        return None

    async def execute(self, plan: Plan, emit: Emit) -> Result:
        await emit(Progress(phase="LOADING", stage="loading model", percent=None))
        self._event(self.entered, plan.job_id).set()
        self.loading.set()
        if self.hold_at == "LOADING":
            await self._wait(plan)
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        if self.hold_at == "RUNNING":
            await self._wait(plan)
        if plan.fence in self._cancelled:
            raise RuntimeFault("CANCELLED", "cancelled")
        raise RuntimeFault("INTERNAL", "scripted runtime has no artifacts")

    async def _wait(self, plan: Plan) -> None:
        cancel = self._event(self._release, f"cancel:{plan.fence}")
        await cancel.wait()
        raise RuntimeFault("CANCELLED", "cancelled")

    async def cancel(self, fence: str) -> None:
        self.cancel_calls.append(fence)
        self._cancelled.add(fence)
        event = self._event(self._release, f"cancel:{fence}")
        event.set()

    async def finish(self, fence: str, keep_warm: bool) -> None:
        self.finish_calls.append((fence, keep_warm))

    async def close(self) -> None:
        return None
