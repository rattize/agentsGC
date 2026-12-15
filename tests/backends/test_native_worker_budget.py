"""U02: a native worker's direct writes stay inside the staging budget.

The audited code only bounded ``write_artifact``.  A worker that receives
``plan.staging`` and writes with its own child process put 101 B into a store
whose effective budget was 64 B; the bytes were only noticed at collection.
``studio.backends.paths.spawn_worker`` is the supported native boundary: the
staging gate reserves the worker's whole output quota before the child starts,
the child runs with ``RLIMIT_FSIZE`` equal to that quota in its own process
group, and a monitor kills the group when the staging tree grows past it.

These regressions fail on the base (no ``spawn_worker``) and pass with the
gate.  The mock and Stable Audio helper paths are unchanged; their old T02
regressions live in ``tests/core/test_storage_capacity.py``.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.backends.paths import spawn_worker, write_artifact
from studio.contracts.runtime import ArtifactCandidate, Result, RuntimeFault
from studio.core.config import LimitsSettings
from studio.storage import objects as objects_module
from studio.storage.objects import ObjectStore
from tests.integration.support import (
    OPERATOR,
    base_config,
    submit_ok,
    wait_terminal,
    write_config,
)

#: The audit's fixture output: a 101 B PNG written directly by the child.
PNG_101 = b"\x89PNG\r\n\x1a\n" + b"\x00" * 93

WRITE_BYTES = (
    "import sys; from pathlib import Path; "
    "Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2]))"
)
SLEEP_FOREVER = "import time; time.sleep(60)"


def _store(tmp_path: Path, limit: int, **limits: int) -> ObjectStore:
    settings = LimitsSettings(
        store_bytes=limit,
        reserve_bytes=limits.pop("reserve_bytes", 0),
        max_artifacts=4,
        max_job_bytes=limits.pop("max_job_bytes", 1024 * 1024),
        **limits,
    )
    store = ObjectStore(tmp_path, settings)
    store.ensure_layout()
    return store


@contextmanager
def _real_mock_app(tmp_path: Path, **limits: int):
    """A real mock-profile app: real adapters, store, runtime and dispatcher."""
    config = base_config(limits=limits)
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    with TestClient(app) as client:
        yield client, app.state.container


@contextmanager
def _capacity_sampler(store: ObjectStore):
    """Poll ``usage() + reserved_bytes`` and report the highest charge seen."""
    peak = {"value": 0}
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            peak["value"] = max(peak["value"], store.capacity_used())
            time.sleep(0.001)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield peak
    finally:
        stop.set()
        thread.join(timeout=10)


def _temp_files(store: ObjectStore) -> list[Path]:
    prefix = objects_module.TEMP_PREFIX
    return [path for path in store.root.rglob(f"{prefix}*") if path.is_file()]


def _object_files(store: ObjectStore) -> list[Path]:
    return [path for path in store.objects_dir.rglob("*") if path.is_file()]


def _asset_count(container) -> int:
    with container.db.connect() as connection:
        return connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]


def _staging_entries(store: ObjectStore) -> list[str]:
    if not store.staging_dir.exists():
        return []
    return sorted(path.name for path in store.staging_dir.iterdir())


def _candidate(name: str = "child.png") -> ArtifactCandidate:
    return ArtifactCandidate(
        relative_path=name,
        role="source",
        format="png",
        media_type="image/png",
        preview_kind=None,
        parent_paths=(),
        metadata={},
    )


# -- the audit case ---------------------------------------------------------


def test_native_child_direct_write_over_budget_fails_disk_full(
    tmp_path: Path, monkeypatch
) -> None:
    """Audit case: cap 64 B, reserve 1 B, a child writes 101 B directly."""
    observed: dict[str, object] = {}

    with _real_mock_app(tmp_path, store_bytes=65, reserve_bytes=1) as (
        client,
        container,
    ):
        adapter = container.adapters["mock"]

        async def run(plan, _emit):
            process = await spawn_worker(
                plan.staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    WRITE_BYTES,
                    str(plan.staging / "child.png"),
                    PNG_101.hex(),
                ],
            )
            try:
                await process.wait()
            except RuntimeFault as fault:
                observed["code"] = fault.code
                observed["returncode"] = process.returncode
                # The boundary removed the worker's tree while it was still
                # excluded, so the fragment never reaches usage().
                observed["left"] = (
                    sorted(path.name for path in plan.staging.iterdir())
                    if plan.staging.exists()
                    else []
                )
                observed["usage"] = container.objects.usage()
                observed["reserved"] = container.objects.reserved_bytes
                raise
            return Result([_candidate()], None, 7, {})

        monkeypatch.setattr(adapter, "run", run)
        with _capacity_sampler(container.objects) as peak:
            accepted = submit_ok(client, OPERATOR, "u02-native-direct-write")
            final = wait_terminal(client, OPERATOR, accepted["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "DISK_FULL", final
        assert final["artifact_ids"] == []
        # The child was stopped by the file-size limit and its bytes removed.
        assert observed["code"] == "DISK_FULL"
        assert observed["returncode"] != 0
        assert observed["left"] == []
        assert observed["usage"] == 0
        assert observed["reserved"] == 0
        # At every sample during the run usage + reserved stayed within 64 B.
        assert peak["value"] <= 64, peak
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert _staging_entries(container.objects) == []
        assert _temp_files(container.objects) == []
        assert _object_files(container.objects) == []
        assert _asset_count(container) == 0


# -- exact fit, delegation and multi-file enforcement -----------------------


def test_native_worker_exact_fit_settles_exactly(tmp_path: Path) -> None:
    """A child that writes exactly the quota succeeds and settles exactly."""
    store = _store(tmp_path, 101, reserve_bytes=1)

    async def scenario() -> None:
        staging = store.new_staging("native-exact-fit")
        process = await spawn_worker(
            staging,
            [
                sys.executable,
                "-I",
                "-c",
                WRITE_BYTES,
                str(staging / "out.bin"),
                ("61" * 100),
            ],
        )
        assert await process.wait() == 0
        assert (staging / "out.bin").stat().st_size == 100
        assert store.usage() == 100
        assert store.reserved_bytes == 0
        assert store.capacity_used() == 100

        # Nothing is left for a second worker: the spawn is refused before the
        # child exists.
        with pytest.raises(RuntimeFault) as excinfo:
            await spawn_worker(
                staging,
                [sys.executable, "-I", "-c", WRITE_BYTES, str(staging / "more.bin"), "61"],
            )
        assert excinfo.value.code == "DISK_FULL"
        assert not (staging / "more.bin").exists()
        assert store.usage() == 100
        assert store.reserved_bytes == 0

    asyncio.run(scenario())


def test_spawn_worker_without_a_gate_delegates_unchanged(tmp_path: Path) -> None:
    """Fake plans and bare temporary directories keep plain subprocesses."""
    bare = tmp_path / "no-gate"
    bare.mkdir()

    async def scenario():
        process = await spawn_worker(
            bare,
            [sys.executable, "-I", "-c", "print('delegated')"],
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await process.communicate()
        return process.returncode, out

    code, out = asyncio.run(scenario())
    assert code == 0
    assert b"delegated" in out


def test_in_process_write_is_refused_while_a_native_worker_owns_the_fence(
    tmp_path: Path,
) -> None:
    """The native exclusion never hides a settled in-process write."""
    store = _store(tmp_path, 101, reserve_bytes=1)

    async def scenario() -> None:
        staging = store.new_staging("native-exclusive")
        process = await spawn_worker(
            staging, [sys.executable, "-I", "-c", SLEEP_FOREVER]
        )
        try:
            with pytest.raises(RuntimeFault) as excinfo:
                write_artifact(staging, "sidecar.bin", b"s" * 10)
            assert excinfo.value.code == "INTERNAL"
            assert not (staging / "sidecar.bin").exists()
            assert store.reserved_bytes == 100
        finally:
            process.kill()
        assert await process.wait() != 0
        assert store.reserved_bytes == 0
        assert store.usage() == 0

    asyncio.run(scenario())


def test_multi_file_native_worker_is_stopped_at_the_quota(tmp_path: Path) -> None:
    """Each file is below the limit; the tree crossing it is still caught."""
    store = _store(tmp_path, 65, reserve_bytes=1)
    script = (
        "import sys, time; from pathlib import Path; root = Path(sys.argv[1])\n"
        "for index in range(5):\n"
        "    (root / f'part-{index}.bin').write_bytes(b'x' * 20)\n"
        "    time.sleep(0.05)\n"
    )

    async def scenario() -> None:
        staging = store.new_staging("native-multi-file")
        process = await spawn_worker(staging, [sys.executable, "-I", "-c", script, str(staging)])
        with pytest.raises(RuntimeFault) as excinfo:
            await process.wait()
        assert excinfo.value.code == "DISK_FULL"
        # No published bytes and no fragment: the boundary dropped the tree
        # before it stopped being excluded from usage().
        assert not staging.exists()
        assert store.usage() == 0
        assert store.reserved_bytes == 0
        assert _temp_files(store) == []

    asyncio.run(scenario())


# -- parallel writers -------------------------------------------------------


def test_native_output_upload_inputs_and_placement_share_the_budget(
    tmp_path: Path,
) -> None:
    """Native output, an upload, private inputs and a placement stay in budget."""
    limit = 1000
    store = _store(tmp_path, limit, reserve_bytes=1, max_job_bytes=150)
    source = store.put_bytes(b"s" * 100)
    fence = "native-parallel"
    staging = store.new_staging(fence)
    store.private_inputs(fence, {str(uuid.uuid4()): source.path})
    assert store.usage() == 200

    async def scenario():
        with _capacity_sampler(store) as peak:

            async def native() -> int:
                process = await spawn_worker(
                    staging,
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        WRITE_BYTES,
                        str(staging / "out.bin"),
                        ("6e" * 100),
                    ],
                )
                return await process.wait()

            def upload():
                path, descriptor = store.new_upload_temp(100)
                try:
                    os.write(descriptor, b"u" * 100)
                finally:
                    os.close(descriptor)
                store.commit_upload_bytes(path, 100)
                try:
                    return store.put_file(path)
                finally:
                    store.discard_upload(path)

            def placement():
                return store.put_bytes(b"p" * 100)

            code, stored_upload, stored_placement = await asyncio.gather(
                native(), asyncio.to_thread(upload), asyncio.to_thread(placement)
            )
        return code, stored_upload, stored_placement, peak

    code, stored_upload, stored_placement, peak = asyncio.run(scenario())
    assert code == 0
    assert stored_upload.bytes == 100
    assert stored_placement.bytes == 100
    assert peak["value"] <= limit - 1, peak
    # source + private input + native output + upload + placement.
    assert store.usage() == 500
    assert store.reserved_bytes == 0
    assert store.capacity_used() == 500
    assert (staging / "out.bin").stat().st_size == 100
    assert _temp_files(store) == []
    assert list(store.incoming_dir.iterdir()) == []


# -- cancellation and restart ----------------------------------------------


def test_cancelled_and_restarted_native_worker_releases_its_quota(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, 65, reserve_bytes=1)

    async def cancelled() -> None:
        staging = store.new_staging("native-cancel")
        process = await spawn_worker(
            staging, [sys.executable, "-I", "-c", SLEEP_FOREVER]
        )
        assert store.reserved_bytes == 64
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=0.2)
        # Cancellation killed the group, released the quota and removed the
        # staging tree.
        assert process.returncode is not None
        assert store.reserved_bytes == 0
        assert store.usage() == 0
        assert not staging.exists()
        assert store._native_excluded == {}

    async def restarted() -> None:
        staging = store.new_staging("native-restart")
        process = await spawn_worker(
            staging, [sys.executable, "-I", "-c", SLEEP_FOREVER]
        )
        assert store.reserved_bytes == 64
        # A new owner on the same root reclaims the staging tree at startup.
        successor = ObjectStore(tmp_path, store.limits)
        successor.ensure_layout()
        successor.recover_orphans(set())
        assert successor.cleanup_all_staging() == 1
        assert successor.reserved_bytes == 0
        assert successor.usage() == 0
        # The previous owner releases its own ledger entry too.
        store.cleanup_staging("native-restart")
        assert store.reserved_bytes == 0
        assert store.usage() == 0
        assert store._native_excluded == {}
        # The reclaimed quota is usable again.
        assert successor.put_bytes(b"r" * 64).bytes == 64
        process.kill()
        assert await process.wait() != 0

    asyncio.run(cancelled())
    asyncio.run(restarted())
