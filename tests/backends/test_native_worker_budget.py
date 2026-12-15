"""U02: a native worker's total output stays inside the staging budget.

The audited code bounded each file with ``RLIMIT_FSIZE`` and relied on a 20 ms
tree walk, so two 48 B files put 96 B on disk in a 64 B store.  The supported
boundary is now a Core-owned streaming output: ``spawn_worker`` reserves the
whole fence quota, makes ``plan.staging`` read-only for the child, and passes a
write descriptor for framed artifacts.  Core checks each frame against the
quota before reading its payload, writes accepted bytes into a private output
area, and moves them into staging only after the leader and every member of its
process group/session are gone.

These regressions fail on the base and pass with the boundary.  The mock and
Stable Audio helper paths are unchanged; their old T02 regressions live in
``tests/core/test_storage_capacity.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from studio.api import fixtures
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

SLEEP_FOREVER = "import time; time.sleep(60)"

#: Send framed artifacts on the Core-owned descriptor.  ``argv[1]`` is a JSON
#: list of ``[relative_path, payload_hex]`` pairs; ``argv[2]`` keeps the child
#: alive long enough for the parent to read the frames.
FRAME_WRITER = """
import json
import os
import struct
import sys
import time

descriptor = int(os.environ["CREATION_WORKER_OUTPUT_FD"])
frames = json.loads(sys.argv[1])
for path, payload_hex in frames:
    payload = bytes.fromhex(payload_hex)
    header = json.dumps({"path": path, "size": len(payload)}).encode()
    frame = struct.pack(">I", len(header)) + header + payload
    view = memoryview(frame)
    while view:
        view = view[os.write(descriptor, view):]
time.sleep(float(sys.argv[2]))
"""

#: Try to create two files in ``plan.staging`` directly.  The tree is
#: read-only for the child, so both writes must fail before a byte exists.
DIRECT_WRITE = """
import sys
from pathlib import Path

root = Path(sys.argv[1])
for name in ("one", "two"):
    try:
        (root / name).write_bytes(b"x" * 48)
    except OSError as exc:
        print(exc.errno, flush=True)
    else:
        print("wrote", flush=True)
"""

#: The audit's V03 shape: the leader forks a descendant and exits 0.  The
#: descendant waits for a release file and would recreate staging afterwards.
DESCENDANT_EXITS = """
import os
import sys
import time
from pathlib import Path

staging, release, finished, pidfile = map(Path, sys.argv[1:])
pid = os.fork()
if pid:
    pidfile.write_text(str(pid))
    os._exit(0)
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
try:
    staging.mkdir(exist_ok=True)
    (staging / "after").write_bytes(b"x" * 48)
except OSError:
    pass
finished.touch()
os._exit(0)
"""

#: The same descendant, but the leader stays alive so cancellation and Core
#: shutdown exercise the kill path rather than the normal leader exit.
DESCENDANT_LIVES = """
import os
import sys
import time
from pathlib import Path

staging, release, finished, pidfile = map(Path, sys.argv[1:])
pid = os.fork()
if pid:
    pidfile.write_text(str(pid))
    time.sleep(60)
    os._exit(0)
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
try:
    staging.mkdir(exist_ok=True)
    (staging / "after").write_bytes(b"x" * 48)
except OSError:
    pass
finished.touch()
os._exit(0)
"""


def _frames(*items: tuple[str, bytes]) -> str:
    import json

    return json.dumps([[path, payload.hex()] for path, payload in items])


def _disk_bytes(store: ObjectStore) -> int:
    """Independent physical bytes below every store directory."""
    total = 0
    native_dir = getattr(store, "native_dir", None)
    for base in (
        store.objects_dir,
        store.staging_dir,
        native_dir,
        store.quarantine_dir,
    ):
        if base is None or not base.exists():
            continue
        for directory, _dirnames, files in os.walk(base):
            for name in files:
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    continue
    return total


@contextmanager
def _disk_sampler(store: ObjectStore):
    peak = {"value": 0}
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            peak["value"] = max(peak["value"], _disk_bytes(store))
            time.sleep(0.001)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield peak
    finally:
        stop.set()
        thread.join(timeout=10)


@contextmanager
def _unrelated_process():
    """A process group that the native boundary must never signal."""
    process = subprocess.Popen(
        [sys.executable, "-I", "-c", SLEEP_FOREVER],
        start_new_session=True,
    )
    try:
        yield process
        assert process.poll() is None, "an unrelated process was signalled"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)


async def _assert_pid_gone(pid: int, pgid: int | None = None) -> None:
    """Wait briefly for the OS to reap a killed descendant."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError(f"descendant {pid} is still alive")
    if pgid is None:
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"process group {pgid} is still alive")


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


def test_native_child_two_frames_over_aggregate_budget_fails_disk_full(
    tmp_path: Path, monkeypatch
) -> None:
    """V02 audit case: cap 64 B, two 48 B frames, never 96 B on disk."""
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
                    FRAME_WRITER,
                    _frames(("one.bin", b"x" * 48), ("two.bin", b"x" * 48)),
                    "0.5",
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
        with (
            _capacity_sampler(container.objects) as peak,
            _disk_sampler(container.objects) as disk,
        ):
            accepted = submit_ok(client, OPERATOR, "u02-native-two-frames")
            final = wait_terminal(client, OPERATOR, accepted["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "DISK_FULL", final
        assert final["artifact_ids"] == []
        # The second frame was rejected before its payload was read or written.
        assert observed["code"] == "DISK_FULL"
        assert observed["returncode"] != 0
        assert observed["left"] == []
        assert observed["usage"] == 0
        assert observed["reserved"] == 0
        # At every sample the ledger and the independent filesystem stayed
        # within the 64 B effective budget; the audit measured 96 B on disk.
        assert peak["value"] <= 64, peak
        assert disk["value"] <= 64, disk
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert _staging_entries(container.objects) == []
        assert _temp_files(container.objects) == []
        assert _object_files(container.objects) == []
        assert _asset_count(container) == 0


def test_native_worker_real_app_exact_fit_publishes(
    tmp_path: Path, monkeypatch
) -> None:
    """A framed 79 B artifact plus its placement fits exactly through Core."""
    png = fixtures.png_checkerboard()
    assert len(png) == 79

    with _real_mock_app(tmp_path, store_bytes=159, reserve_bytes=1) as (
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
                    FRAME_WRITER,
                    _frames(("child.png", png)),
                    "0.1",
                ],
            )
            assert await process.wait() == 0
            return Result([_candidate()], None, 7, {})

        monkeypatch.setattr(adapter, "run", run)
        with (
            _capacity_sampler(container.objects) as peak,
            _disk_sampler(container.objects) as disk,
        ):
            accepted = submit_ok(client, OPERATOR, "u02-native-app-exact-fit")
            final = wait_terminal(client, OPERATOR, accepted["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert peak["value"] <= 158, peak
        assert disk["value"] <= 158, disk
        assert container.objects.usage() == 79
        assert container.objects.reserved_bytes == 0
        assert container.objects.capacity_used() == 79
        assert _staging_entries(container.objects) == []
        assert _temp_files(container.objects) == []
        assert _object_files(container.objects) != []


def test_native_child_direct_write_is_denied_before_writing(tmp_path: Path) -> None:
    """V02: a child cannot create files in the read-only staging tree."""
    store = _store(tmp_path, 64)

    async def scenario() -> None:
        staging = store.new_staging("native-direct-denied")
        process = await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", DIRECT_WRITE, str(staging)],
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await process.communicate()
        assert process.returncode == 0
        # Both writes failed with EACCES before any byte was created.
        assert out.decode().split() == ["13", "13"], out
        assert not (staging / "one").exists()
        assert not (staging / "two").exists()
        assert store.usage() == 0
        assert store.reserved_bytes == 0
        assert _disk_bytes(store) == 0

    asyncio.run(scenario())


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
                FRAME_WRITER,
                _frames(("out.bin", b"a" * 100)),
                "0.1",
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
                [
                    sys.executable,
                    "-I",
                    "-c",
                    FRAME_WRITER,
                    _frames(("more.bin", b"a")),
                    "0.1",
                ],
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
    """Each frame is below the limit; the aggregate crossing it is caught."""
    store = _store(tmp_path, 65, reserve_bytes=1)
    frames = _frames(
        *((f"part-{index}.bin", b"x" * 20) for index in range(5))
    )

    async def scenario() -> None:
        staging = store.new_staging("native-multi-file")
        process = await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", FRAME_WRITER, frames, "0.2"],
        )
        with pytest.raises(RuntimeFault) as excinfo:
            await process.wait()
        assert excinfo.value.code == "DISK_FULL"
        # No published bytes and no fragment: the boundary dropped the tree
        # before it stopped being excluded from usage().
        assert not staging.exists()
        assert store.usage() == 0
        assert store.reserved_bytes == 0
        assert _temp_files(store) == []
        assert _disk_bytes(store) == 0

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
                        FRAME_WRITER,
                        _frames(("out.bin", b"n" * 100)),
                        "0.1",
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


def test_native_worker_valid_artifact_and_placement_fit_exactly(
    tmp_path: Path,
) -> None:
    """A valid 79 B artifact plus its 79 B placement fits exactly in 158 B."""
    store = _store(tmp_path, 158)
    png = fixtures.png_checkerboard()
    assert len(png) == 79

    async def scenario() -> None:
        staging = store.new_staging("native-exact-publish")
        process = await spawn_worker(
            staging,
            [
                sys.executable,
                "-I",
                "-c",
                FRAME_WRITER,
                _frames(("child.png", png)),
                "0.1",
            ],
        )
        with (
            _capacity_sampler(store) as peak,
            _disk_sampler(store) as disk,
        ):
            assert await process.wait() == 0
            assert (staging / "child.png").read_bytes() == png
            collected = store.collect([_candidate()], staging)
        assert collected[0].bytes == 79
        assert peak["value"] <= 158, peak
        assert disk["value"] <= 158, disk
        assert store.usage() == 158
        assert store.reserved_bytes == 0
        assert store.capacity_used() == 158
        assert _temp_files(store) == []

    asyncio.run(scenario())


# -- descendants and process-group ownership --------------------------------


def test_wait_reaps_descendant_before_releasing_the_fence(tmp_path: Path) -> None:
    """V03: a leader exits 0; wait() must not return until its child is gone."""
    store = _store(tmp_path, 64)
    release = tmp_path / "release"
    finished = tmp_path / "finished"
    pidfile = tmp_path / "pid"

    async def scenario() -> None:
        staging = store.new_staging("native-descendant")
        with _unrelated_process():
            process = await spawn_worker(
                staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    DESCENDANT_EXITS,
                    str(staging),
                    str(release),
                    str(finished),
                    str(pidfile),
                ],
            )
            assert await process.wait() == 0
            descendant = int(pidfile.read_text())
            # wait() already killed and reaped the descendant before it
            # released the reservation.
            await _assert_pid_gone(descendant, process.pid)
            assert store.reserved_bytes == 0
            assert store.usage() == 0
            store.cleanup_staging("native-descendant")
            assert not staging.exists()
            release.touch()
            await asyncio.sleep(0.2)
            assert not finished.exists()
            assert not staging.exists()

    asyncio.run(scenario())


def test_cancel_reaps_descendant_before_releasing_the_fence(tmp_path: Path) -> None:
    """V03: cancelling wait() kills the whole group, not just the leader."""
    store = _store(tmp_path, 64)
    release = tmp_path / "release"
    finished = tmp_path / "finished"
    pidfile = tmp_path / "pid"

    async def scenario() -> None:
        staging = store.new_staging("native-descendant-cancel")
        with _unrelated_process():
            process = await spawn_worker(
                staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    DESCENDANT_LIVES,
                    str(staging),
                    str(release),
                    str(finished),
                    str(pidfile),
                ],
            )
            deadline = time.monotonic() + 5
            while not pidfile.exists():
                assert time.monotonic() < deadline, "the descendant never started"
                await asyncio.sleep(0.01)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=0.2)
            descendant = int(pidfile.read_text())
            await _assert_pid_gone(descendant, process.pid)
            assert store.reserved_bytes == 0
            assert store.usage() == 0
            store.cleanup_staging("native-descendant-cancel")
            assert not staging.exists()
            release.touch()
            await asyncio.sleep(0.2)
            assert not finished.exists()
            assert not staging.exists()

    asyncio.run(scenario())


def test_cleanup_staging_reaps_descendant_before_releasing_the_fence(
    tmp_path: Path,
) -> None:
    """V03: Core cleanup stops the group before removing staging or settling."""
    store = _store(tmp_path, 64)
    release = tmp_path / "release"
    finished = tmp_path / "finished"
    pidfile = tmp_path / "pid"

    async def scenario() -> None:
        staging = store.new_staging("native-descendant-cleanup")
        with _unrelated_process():
            process = await spawn_worker(
                staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    DESCENDANT_LIVES,
                    str(staging),
                    str(release),
                    str(finished),
                    str(pidfile),
                ],
            )
            deadline = time.monotonic() + 5
            while not pidfile.exists():
                assert time.monotonic() < deadline, "the descendant never started"
                await asyncio.sleep(0.01)
            store.cleanup_staging("native-descendant-cleanup")
            descendant = int(pidfile.read_text())
            await _assert_pid_gone(descendant, process.pid)
            assert store.reserved_bytes == 0
            assert store.usage() == 0
            assert not staging.exists()
            release.touch()
            await asyncio.sleep(0.2)
            assert not finished.exists()
            assert not staging.exists()
            with contextlib.suppress(RuntimeFault, TimeoutError):
                await process.wait()

    asyncio.run(scenario())


def test_cleanup_all_staging_reaps_descendant_before_releasing_the_fence(
    tmp_path: Path,
) -> None:
    """V03: Core shutdown also reaps the whole group before reclaiming."""
    store = _store(tmp_path, 64)
    release = tmp_path / "release"
    finished = tmp_path / "finished"
    pidfile = tmp_path / "pid"

    async def scenario() -> None:
        staging = store.new_staging("native-descendant-shutdown")
        with _unrelated_process():
            process = await spawn_worker(
                staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    DESCENDANT_LIVES,
                    str(staging),
                    str(release),
                    str(finished),
                    str(pidfile),
                ],
            )
            deadline = time.monotonic() + 5
            while not pidfile.exists():
                assert time.monotonic() < deadline, "the descendant never started"
                await asyncio.sleep(0.01)
            assert store.cleanup_all_staging() == 1
            descendant = int(pidfile.read_text())
            await _assert_pid_gone(descendant, process.pid)
            assert store.reserved_bytes == 0
            assert store.usage() == 0
            assert not staging.exists()
            release.touch()
            await asyncio.sleep(0.2)
            assert not finished.exists()
            assert not staging.exists()
            with contextlib.suppress(RuntimeFault, TimeoutError):
                await process.wait()

    asyncio.run(scenario())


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
