"""W6/CS-01/CS-10: process-level ownership, SIGKILL recovery and LOADING.

Every test here starts the real ASGI application in a **separate OS process**
with a temporary data root.  The parent never imports the application container
for these cases; it only speaks HTTP and reads the SQLite/object store state.

The second-Core test proves that a competing process cannot serve or mutate the
first process's jobs, slots, inputs, staging or objects.  The SIGKILL test proves
that a real restart interrupts active jobs, resumes compatible queued jobs and
preserves completed assets.  The LOADING test holds a real mock load at a
barrier and observes the durable state through REST before killing the server.
"""

from __future__ import annotations

import hashlib
import fcntl
import json
import os
import select
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Self
import httpx
import pytest

from tests.integration.support import (
    OPERATOR,
    base_config,
    download,
    get_job,
    objects_files,
    submit_ok,
    wait_job,
    write_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = "tests.integration._server_helper"

# One CPU model proves a completed asset survives.  The GPU model is used for
# the running/queued pair; the fake runtime keeps it model-free and offline.
MODELS = [
    {"id": "mock-image", "lane": "cpu"},
    {"id": "mock-audio", "lane": "cpu"},
    {"id": "mock-mesh", "lane": "cpu"},
    {"id": "mock-voxel", "lane": "gpu", "peak_vram_mib": 1024},
]


class RealServer:
    """A real uvicorn process bound to an ephemeral loopback port."""

    def __init__(
        self,
        data_dir: Path,
        config_path: Path,
        *,
        env: dict[str, str] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.config_path = config_path
        self.env = env
        self.process: subprocess.Popen[str] | None = None
        self.base_url = ""

    def __enter__(self) -> Self:
        environment = os.environ.copy()
        environment.update(
            {
                "PYTHONUNBUFFERED": "1",
                "CUDA_VISIBLE_DEVICES": "",
            }
        )
        if self.env:
            environment.update(self.env)
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                HELPER,
                "serve",
                str(self.data_dir),
                str(self.config_path),
                "0",
            ],
            cwd=REPO_ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready = self._read_ready()
        assert ready.get("ready") is True, ready
        self.base_url = f"http://127.0.0.1:{int(ready['port'])}"
        return self

    def _read_ready(self, timeout: float = 30.0) -> dict:
        assert self.process is not None and self.process.stdout is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            readable, _, _ = select.select([self.process.stdout], [], [], 0.2)
            if not readable:
                if self.process.poll() is not None:
                    break
                continue
            line = self.process.stdout.readline()
            if line:
                return json.loads(line)
        stderr = self._stderr()
        raise AssertionError(
            f"real server did not become ready; rc={self.process.poll()}; stderr={stderr[-2000:]}"
        )

    def _stderr(self) -> str:
        if self.process is None or self.process.stderr is None:
            return ""
        try:
            return self.process.stderr.read()
        except Exception:  # noqa: BLE001  # pragma: no cover - diagnostics only
            return ""

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=15.0)

    def kill(self) -> None:
        assert self.process is not None
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=20)

    def stop(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover - cleanup
            self.process.kill()
            self.process.wait(timeout=10)

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


def _snapshot(data_dir: Path) -> dict[str, object]:
    """Logical job/slot/input state plus the bytes of every stored file."""
    database = data_dir / "studio.db"
    connection = sqlite3.connect(database)
    try:
        jobs = connection.execute(
            "SELECT id, state, revision, fence FROM jobs ORDER BY id"
        ).fetchall()
        slots = connection.execute(
            "SELECT slot_id, job_id, fence FROM slots ORDER BY slot_id"
        ).fetchall()
        inputs = connection.execute(
            "SELECT job_id, asset_id, ordinal FROM job_inputs ORDER BY job_id, ordinal"
        ).fetchall()
        assets = connection.execute(
            "SELECT id, storage_key, sha256, tombstone_at FROM assets ORDER BY id"
        ).fetchall()
        audit = connection.execute(
            "SELECT COUNT(*) FROM audit_log WHERE kind = 'startup_recovery'"
        ).fetchone()[0]
    finally:
        connection.close()
    objects = {}
    root = data_dir / "objects"
    if root.exists():
        for path in sorted(root.rglob("*")):
            if path.is_file():
                objects[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    staging = (
        sorted(path.name for path in (data_dir / "staging").iterdir())
        if (data_dir / "staging").exists()
        else []
    )
    return {
        "jobs": jobs,
        "slots": slots,
        "inputs": inputs,
        "assets": assets,
        "startup_recovery_rows": int(audit),
        "objects": objects,
        "staging": staging,
    }


def _wait_state(
    client: httpx.Client, job_id: str, states: tuple[str, ...], timeout: float = 30.0
) -> dict:
    deadline = time.monotonic() + timeout
    document: dict = {}
    while time.monotonic() < deadline:
        document = get_job(client, OPERATOR, job_id)
        if document["state"] in states:
            return document
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach {states}; last={document}")


def _start_three_jobs(server: RealServer) -> tuple[dict, dict, dict]:
    with server.client() as client:
        succeeded = submit_ok(
            client, OPERATOR, "process-keep-0001", model="mock-image", prompt="keep"
        )
        succeeded = _wait_state(client, succeeded["id"], ("SUCCEEDED",))
        running = submit_ok(
            client,
            OPERATOR,
            "process-run-0001",
            model="mock-voxel",
            prompt="run",
            simulate="stall",
        )
        running = _wait_state(client, running["id"], ("RUNNING",))
        queued = submit_ok(
            client, OPERATOR, "process-queue-0001", model="mock-voxel", prompt="queued"
        )
        queued = _wait_state(client, queued["id"], ("QUEUED",))
        return succeeded, running, queued


def test_second_real_process_on_the_same_root_refuses_and_preserves_state(
    tmp_path: Path,
) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"

    with RealServer(data_dir, config_path) as first, first.client() as client:
        succeeded, running, queued = _start_three_jobs(first)
        before = _snapshot(data_dir)
        jobs = {row[0]: row[1:] for row in before["jobs"]}
        assert jobs[succeeded["id"]][0] == "SUCCEEDED"
        assert jobs[succeeded["id"]][2] is None
        assert jobs[queued["id"]][0] == "QUEUED"
        assert jobs[queued["id"]][2] is None
        assert jobs[running["id"]][0] == "RUNNING"
        assert jobs[running["id"]][2] is not None

        contender = subprocess.run(
            [
                sys.executable,
                "-m",
                HELPER,
                "serve",
                str(data_dir),
                str(config_path),
                "0",
            ],
            cwd=REPO_ROOT,
            check=False,
            env={**os.environ, "CUDA_VISIBLE_DEVICES": "", "PYTHONUNBUFFERED": "1"},
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert contender.returncode != 0, contender.stdout
        assert '"ready": true' not in contender.stdout
        # The refusal is sanitised: no host path or configuration values.
        assert str(data_dir) not in contender.stderr
        assert "STORE_LOCKED" in contender.stderr

        after = _snapshot(data_dir)
        assert after == before

        # The first process is still the owner and still serves the live job.
        assert get_job(client, OPERATOR, running["id"])["state"] == "RUNNING"
        assert get_job(client, OPERATOR, queued["id"])["state"] == "QUEUED"
        kept = get_job(client, OPERATOR, succeeded["id"])
        assert kept["state"] == "SUCCEEDED"
        assert download(client, OPERATOR, kept["artifact_ids"][0]).status_code == 200
        assert first.process is not None and first.process.poll() is None


def test_graceful_shutdown_hands_off_without_a_stale_writer(tmp_path: Path) -> None:
    """T01: a real second process owns the store while the old writer waits.

    The first process is stopped gracefully (uvicorn's lifespan shutdown, the
    same path a SIGTERM to a real service runs) while its success-publication
    thread is held at a barrier.  Shutdown releases the data-root lock so a
    second real process can start; releasing the old writer afterwards must not
    change a single SQLite row or store file.
    """
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"
    barrier = tmp_path / "publish-barrier"
    shutdown = tmp_path / "graceful-shutdown"

    first = RealServer(
        data_dir,
        config_path,
        env={
            "CREATION_TEST_PUBLISH_BARRIER": str(barrier),
            "CREATION_TEST_SHUTDOWN_FILE": str(shutdown),
        },
    )
    first.__enter__()
    try:
        with first.client() as client:
            job = submit_ok(
                client, OPERATOR, "process-handoff-publish-01", model="mock-image"
            )
            deadline = time.monotonic() + 30
            while not barrier.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert barrier.exists(), "the publication barrier was never reached"
            assert first.process is not None and first.process.poll() is None

            # Graceful stop: the helper runs the ASGI lifespan shutdown, which
            # cancels the dispatcher but cannot cancel the blocked OS thread.
            # Shutdown must keep the data-root lock until that tracked writer
            # finishes, so a contender cannot acquire it yet.
            shutdown.write_text("stop", encoding="utf-8")
            acquired = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                descriptor = os.open(data_dir / "studio.lock", os.O_RDWR)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    pass
                else:
                    acquired = True
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)
                if acquired:
                    break
                time.sleep(0.05)
            assert not acquired, (
                "shutdown released the store while its publication was blocked"
            )
            assert first.process.poll() is None, (
                "the old writer had already finished; the hand-off was not in flight"
            )
            before = _snapshot(data_dir)
            jobs = {row[0]: row[1] for row in before["jobs"]}
            assert jobs[job["id"]] == "POST_PROCESSING"
            assert before["assets"] == []

            # Release the writer: it finishes under the old ownership, then the
            # process exits and only then is the root available.
            barrier.unlink()
            assert first.process.wait(timeout=30) == 0
            after_first = _snapshot(data_dir)
            jobs = {row[0]: row[1] for row in after_first["jobs"]}
            assert jobs[job["id"]] == "SUCCEEDED", after_first["jobs"]
            assert after_first["assets"], "the completed publication lost its assets"

        # A second real process now acquires the root and sees the completed
        # job, with no write arriving after the hand-off.
        with RealServer(data_dir, config_path) as second, second.client() as client:
            acquired_snapshot = _snapshot(data_dir)
            # A new owner legitimately appends its own startup-recovery audit
            # rows; every durable job/slot/input/asset/file must be identical.
            for key in ("jobs", "slots", "inputs", "assets", "objects", "staging"):
                assert acquired_snapshot[key] == after_first[key], (
                    f"the old writer changed the new owner's {key}"
                )
            jobs = {row[0]: row[1] for row in acquired_snapshot["jobs"]}
            assert jobs[job["id"]] == "SUCCEEDED"

            # The new owner still serves a normal job after the hand-off.
            fresh = submit_ok(
                client, OPERATOR, "process-handoff-after-01", prompt="after"
            )
            fresh = _wait_state(client, fresh["id"], ("SUCCEEDED",))
            assert fresh["artifact_ids"]
            assert download(client, OPERATOR, fresh["artifact_ids"][0]).status_code == 200
    finally:
        barrier.unlink(missing_ok=True)
        first.stop()


def test_sigkill_restart_interrupts_running_resumes_queued_and_preserves_succeeded(
    tmp_path: Path,
) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"

    with RealServer(data_dir, config_path) as first:
        succeeded, running, queued = _start_three_jobs(first)
        with first.client() as client:
            original = download(client, OPERATOR, succeeded["artifact_ids"][0]).content
        first.kill()

    with RealServer(data_dir, config_path) as second, second.client() as client:
        interrupted = wait_job(client, OPERATOR, running["id"], ("INTERRUPTED",), timeout=30)
        assert interrupted["error"] == {
            "code": "RESTARTED",
            "message": "Interrupted",
        }
        assert interrupted["artifact_ids"] == []

        resumed = wait_job(client, OPERATOR, queued["id"], ("SUCCEEDED",), timeout=30)
        assert resumed["artifact_ids"]

        kept = get_job(client, OPERATOR, succeeded["id"])
        assert kept["state"] == "SUCCEEDED"
        assert download(client, OPERATOR, succeeded["artifact_ids"][0]).content == original

        connection = sqlite3.connect(data_dir / "studio.db")
        try:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL"
                ).fetchone()[0]
                == 0
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM jobs WHERE fence IS NOT NULL").fetchone()[
                    0
                ]
                == 0
            )
        finally:
            connection.close()
        staging = data_dir / "staging"
        assert not staging.exists() or not any(staging.iterdir())


def test_loading_is_visible_over_rest_and_a_restart_interrupts_it(
    tmp_path: Path,
) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"
    barrier = tmp_path / "loading-barrier"

    with (
        RealServer(
            data_dir,
            config_path,
            env={"CREATION_TEST_LOADING_BARRIER": str(barrier)},
        ) as first,
        first.client() as client,
    ):
        job = submit_ok(
            client,
            OPERATOR,
            "process-loading-0001",
            model="mock-voxel",
            prompt="cold",
        )
        deadline = time.monotonic() + 20
        document = get_job(client, OPERATOR, job["id"])
        while document["state"] != "LOADING" and time.monotonic() < deadline:
            time.sleep(0.02)
            document = get_job(client, OPERATOR, job["id"])
        assert barrier.exists(), "the mock load barrier was never reached"
        assert document["state"] == "LOADING", document
        assert document["progress"]["stage"] == "loading model"
        assert document["artifact_ids"] == []
        first.kill()

    # The next process has no barrier: the persisted LOADING job is recovered,
    # not executed, and a fresh job still succeeds.
    with RealServer(data_dir, config_path) as second, second.client() as client:
        interrupted = wait_job(client, OPERATOR, job["id"], ("INTERRUPTED",), timeout=30)
        assert interrupted["error"]["code"] == "RESTARTED"
        assert interrupted["artifact_ids"] == []
        after = wait_job(
            client,
            OPERATOR,
            submit_ok(client, OPERATOR, "process-after-loading-01", prompt="after")["id"],
            ("SUCCEEDED",),
            timeout=30,
        )
        assert after["artifact_ids"]


def test_objects_are_untouched_by_a_refused_second_process(tmp_path: Path) -> None:
    """A narrower guard for the object store: no file bytes change on refusal."""
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"

    with RealServer(data_dir, config_path) as first, first.client() as client:
        job = submit_ok(client, OPERATOR, "process-object-0001", prompt="object")
        job = wait_job(client, OPERATOR, job["id"], ("SUCCEEDED",), timeout=30)
        asset_id = job["artifact_ids"][0]
        original = download(client, OPERATOR, asset_id).content
        files_before = {
            str(path.relative_to(data_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in objects_files(data_dir)
        }
        assert files_before

        contender = subprocess.run(
            [
                sys.executable,
                "-m",
                HELPER,
                "serve",
                str(data_dir),
                str(config_path),
                "0",
            ],
            cwd=REPO_ROOT,
            check=False,
            env={**os.environ, "CUDA_VISIBLE_DEVICES": "", "PYTHONUNBUFFERED": "1"},
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert contender.returncode != 0

        files_after = {
            str(path.relative_to(data_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in objects_files(data_dir)
        }
        assert files_after == files_before
        assert download(client, OPERATOR, asset_id).content == original


@pytest.mark.parametrize("model", ["mock-image", "mock-audio", "mock-mesh", "mock-voxel"])
def test_process_level_mock_pipeline_is_offline(tmp_path: Path, model: str) -> None:
    """The real process serves every mock format without a model or network."""
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"
    with RealServer(data_dir, config_path) as server, server.client() as client:
        job = submit_ok(
            client,
            OPERATOR,
            f"process-format-{model}-01",
            model=model,
            prompt=f"format {model}",
        )
        job = wait_job(client, OPERATOR, job["id"], ("SUCCEEDED",), timeout=30)
        assert job["artifact_ids"]
        content = download(client, OPERATOR, job["artifact_ids"][0])
        assert content.status_code == 200
        assert content.content


def test_second_process_does_not_serve_http(tmp_path: Path) -> None:
    """Even if a refused process somehow starts, it must not answer requests."""
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=MODELS))
    data_dir = tmp_path / "data"
    with RealServer(data_dir, config_path) as first, first.client() as client:
        contender = subprocess.Popen(
            [
                sys.executable,
                "-m",
                HELPER,
                "serve",
                str(data_dir),
                str(config_path),
                "0",
            ],
            cwd=REPO_ROOT,
            env={**os.environ, "CUDA_VISIBLE_DEVICES": "", "PYTHONUNBUFFERED": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = contender.communicate(timeout=45)
        assert contender.returncode != 0, stdout
        assert '"ready": true' not in stdout
        assert str(data_dir) not in stderr
        assert client.get("/v1/projects", headers=OPERATOR).status_code == 200
