"""CS-18: the built wheel carries every runtime asset and runs outside a checkout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

WHEEL_SCRIPT = """
import json
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

import studio.app
from studio.app import create_app

config_path = Path(sys.argv[1])
data_dir = Path(sys.argv[2])
headers = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
app = create_app(data_dir=data_dir, config_path=config_path, profile="mock")
with TestClient(app) as client:
    response = client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": "wheel-key-0001"},
        json={
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "wheel"},
        },
    )
    if response.status_code != 202:
        raise SystemExit(f"submit failed: {response.status_code} {response.text}")
    job_id = response.json()["id"]
    deadline = time.time() + 20
    document = response.json()
    while time.time() < deadline:
        document = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
        if document["state"] in {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"}:
            break
        time.sleep(0.05)
    print(json.dumps({"state": document["state"], "artifacts": document["artifact_ids"]}))
    if document["state"] != "SUCCEEDED" or not document["artifact_ids"]:
        raise SystemExit(f"job did not complete: {document}")
"""


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory) -> tuple[Path, Path]:
    uv = shutil.which("uv")
    if uv is None:  # pragma: no cover - the project mandates uv
        pytest.fail("uv is required to build the distribution wheel")
    output = tmp_path_factory.mktemp("wheel-output")
    environment = {**os.environ, "UV_OFFLINE": "1"}
    result = subprocess.run(
        [uv, "build", "--offline", "--wheel", "--out-dir", str(output)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    wheels = sorted(output.glob("*.whl"))
    assert len(wheels) == 1
    unpacked = tmp_path_factory.mktemp("wheel-unpacked")
    with zipfile.ZipFile(wheels[0]) as archive:
        archive.extractall(unpacked)
    return wheels[0], unpacked


def test_wheel_contains_runtime_assets(built_wheel) -> None:
    wheel, unpacked = built_wheel
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    for required in (
        "studio/runtime/native_supervisor.py",
        "studio/_assets/migrations/0001_init.sql",
        "studio/_assets/migrations/0002_session_credential.sql",
        "studio/_assets/migrations/0003_job_execution_snapshot.sql",
        "studio/_assets/contracts/interfaces/job-transitions.json",
        "studio/_assets/contracts/interfaces/runtime.pyi",
        "studio/_assets/contracts/schemas/types.json",
        "studio/_assets/contracts/openapi.yaml",
    ):
        assert required in names
    assert (unpacked / "studio" / "_assets").is_dir()


def test_wheel_runs_from_an_empty_directory(built_wheel, tmp_path) -> None:
    _wheel, unpacked = built_wheel
    work = tmp_path / "empty"
    work.mkdir()
    config = work / "studio.yaml"
    config.write_text(
        "backends:\n"
        "  mock:\n"
        "    type: mock\n"
        "    models: [mock-image, mock-audio, mock-mesh, mock-voxel]\n",
        encoding="utf-8",
    )
    data = work / "data"
    environment = {**os.environ, "PYTHONPATH": str(unpacked)}
    environment.pop("CREATION_CONFIG", None)
    environment.pop("CREATION_DATA_DIR", None)
    environment.pop("CREATION_PROFILE", None)

    result = subprocess.run(
        [sys.executable, "-c", WHEEL_SCRIPT, str(config), str(data)],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=120,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout.strip().splitlines()[-1])
    assert summary["state"] == "SUCCEEDED"
    assert summary["artifacts"]

    digest = subprocess.run(
        [sys.executable, "-m", "studio.core.config", "digest"],
        cwd=work,
        input="wheel-token-0123456789abcdef0123456789\n",
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
    )
    assert digest.returncode == 0, digest.stderr
    assert len(digest.stdout.strip()) == 64
