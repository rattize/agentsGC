"""CS-01: one data root is owned by one Core for its whole lifetime."""

from __future__ import annotations

import hashlib
import json
import select
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.core.container import Container
from studio.core.storelock import StoreLocked
from tests.core.fakes import FakeClock, FakeRuntime, build_container, core_app

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = "tests.core._storelock_helper"
OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}


def _spawn(mode: str, data_dir: Path, *extra: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", HELPER, mode, str(data_dir), *extra],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _read_ready(process: subprocess.Popen[str], timeout: float = 15.0) -> dict:
    assert process.stdout is not None
    deadline = time.time() + timeout
    while time.time() < deadline:
        ready, _, _ = select.select([process.stdout], [], [], 0.2)
        if ready:
            line = process.stdout.readline()
            if line:
                return json.loads(line)
        if process.poll() is not None:
            break
    stderr = "" if process.stderr is None else process.stderr.read()
    raise AssertionError(f"helper did not become ready: {stderr}")


def _snapshot(data_dir: Path) -> dict:
    database = data_dir / "studio.db"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        jobs = connection.execute("SELECT id, state, fence FROM jobs ORDER BY id").fetchall()
        slots = connection.execute(
            "SELECT slot_id, job_id, fence FROM slots ORDER BY slot_id"
        ).fetchall()
        inputs = connection.execute("SELECT COUNT(*) FROM job_inputs").fetchone()[0]
        assets = connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    digest = hashlib.sha256(database.read_bytes()).hexdigest()
    staging = sorted(path.name for path in (data_dir / "staging").iterdir())
    objects = sorted(path.name for path in (data_dir / "objects").rglob("*"))
    return {
        "jobs": jobs,
        "slots": slots,
        "inputs": inputs,
        "assets": assets,
        "db_sha256": digest,
        "staging": staging,
        "objects": objects,
    }


def _wait_terminal(client, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    document = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()
    while time.time() < deadline:
        document = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()
        if document["state"] in {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"}:
            return document
        time.sleep(0.05)
    return document


def test_second_core_on_same_root_refuses_and_preserves_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "shared-data"
    holder = _spawn("hold", data_dir)
    try:
        ready = _read_ready(holder)
        job_id = ready["job_id"]
        before = _snapshot(data_dir)
        assert before["jobs"] == [(job_id, "RUNNING", ready["fence"])]
        assigned = [slot for slot in before["slots"] if slot[1] is not None]
        assert assigned == [("cpu:0", job_id, ready["fence"])]
        assert before["staging"] == [ready["fence"]]

        contender = _spawn("serve", data_dir)
        stdout, stderr = contender.communicate(timeout=30)
        assert contender.returncode != 0, stdout
        assert "SERVED" not in stdout
        # The refusal log is sanitised: no host data path.
        assert str(data_dir) not in stderr

        after = _snapshot(data_dir)
        assert after == before

        # A different data root still serves CPU work while the GPU runtime is
        # unavailable and the first root stays locked.
        class UnavailableRuntime(FakeRuntime):
            async def start(self) -> None:
                raise RuntimeFault("CLEANUP_UNVERIFIED", "worker recovery unavailable")

        with core_app(
            tmp_path / "other-root",
            runtime=UnavailableRuntime(),
            clock=FakeClock(),
            start_dispatcher=True,
        ) as (client, container):
            container.dispatcher.tick_seconds = 0.05
            response = client.post(
                "/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": "other-root-key-01"},
                json={
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "cpu"},
                },
            )
            assert response.status_code == 202
            assert _wait_terminal(client, response.json()["id"])["state"] == "SUCCEEDED"
    finally:
        holder.kill()
        holder.wait(timeout=10)

    # SIGKILL released the kernel lock; a fresh Core recovers the interrupted
    # job, releases its slot and clears staging.
    recovered = _spawn("recover", data_dir, job_id)
    stdout, stderr = recovered.communicate(timeout=30)
    assert recovered.returncode == 0, stderr
    summary = json.loads(stdout.strip().splitlines()[-1])
    assert summary["state"] == "INTERRUPTED"
    assert summary["error"]["code"] == "RESTARTED"
    assert summary["slots_assigned"] == 0
    assert summary["staging"] == []


def test_failed_start_releases_the_lock(tmp_path: Path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    container.close()

    original = container.db.initialize

    def fail() -> int:
        raise RuntimeError("migration failed")

    container.db.initialize = fail  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        container.start()
    container.db.initialize = original  # type: ignore[method-assign]
    # The lock must be free again after the failed startup.
    container.start()
    container.close()


def test_store_lock_is_exclusive_in_one_process(tmp_path: Path) -> None:
    first = build_container(tmp_path, clock=FakeClock())
    try:
        contender = Container(first.settings, clock=FakeClock())
        with pytest.raises(StoreLocked):
            contender.start()
    finally:
        first.close()
    # After release the same root can be opened again.
    again = build_container(tmp_path, clock=FakeClock())
    again.close()


def test_lock_file_and_data_root_are_private(tmp_path: Path) -> None:
    container = build_container(tmp_path / "root", clock=FakeClock())
    root = container.settings.data_dir
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "studio.lock").stat().st_mode & 0o777 == 0o600
    container.close()
