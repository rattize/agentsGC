"""R06: one shared capacity reservation across every writer.

The audit reproduced two concurrent writers that both passed the same quota
check and stored 158 bytes against a 157 byte budget.  These regressions use a
barrier inside the capacity probe so the race is deterministic: on the audited
code both writers pass and the budget is exceeded, on the fixed code the ledger
refuses the writer that does not fit and the store never over-commits.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.api.assets import _receive_upload
from studio.api.errors import ApiError
from studio.app import create_app
from studio.backends.paths import write_artifact
from studio.contracts.runtime import ArtifactCandidate, RuntimeFault
from studio.core.config import LimitsSettings
from studio.storage import objects as objects_module
from studio.storage.objects import ObjectStore, StorageError
from studio.storage.staging import staging_limit, staging_write
from tests.core.fakes import FakeRuntime, core_app
from tests.integration.support import (
    base_config,
    submit_ok,
    wait_terminal,
    write_config,
)

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
PAYLOAD = fixtures.png_checkerboard()
SIZE = len(PAYLOAD)


class FakeRequest:
    """A body stream that records which frames were pulled."""

    def __init__(self, chunks, *, headers=None):
        self._chunks = list(chunks)
        self.headers = headers or {}
        self.pulled: list[bytes] = []

    def stream(self):
        async def generator():
            for chunk in self._chunks:
                self.pulled.append(chunk)
                yield chunk

        return generator()


def _store(tmp_path: Path, limit: int, **limits) -> ObjectStore:
    settings = LimitsSettings(
        store_bytes=limit,
        reserve_bytes=limits.pop("reserve_bytes", 0),
        max_artifacts=4,
        max_job_bytes=1024 * 1024,
        **limits,
    )
    store = ObjectStore(tmp_path, settings)
    store.ensure_layout()
    return store


@contextmanager
def _capacity_sampler(store: ObjectStore):
    """Poll the ledger while a job runs and report the highest charge seen.

    ``capacity_used`` reads ``usage() + reserved_bytes`` under the ledger lock,
    so the sample cannot straddle a rename.  The fallback keeps the sampler
    usable against the audited base, which has no such helper.
    """
    peak = {"value": 0}
    stop = threading.Event()

    def sample() -> int:
        reader = getattr(store, "capacity_used", None)
        if reader is not None:
            return reader()
        with store._lock:
            return store.usage() + store._reserved

    def run() -> None:
        while not stop.is_set():
            peak["value"] = max(peak["value"], sample())
            time.sleep(0.001)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield peak
    finally:
        stop.set()
        thread.join(timeout=10)


@contextmanager
def _real_mock_app(tmp_path: Path, **limits):
    """A real mock-profile app (real adapters, real dispatcher)."""
    config = base_config(limits=limits)
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    with TestClient(app) as client:
        yield client, app.state.container


def _submit_job(client, key: str) -> dict:
    response = client.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "budget"},
        },
    )
    assert response.status_code == 202, response.text
    return response.json()


async def _drive(container) -> None:
    await container.dispatcher.tick()
    await container.dispatcher.drain()


def _rendezvous(store: ObjectStore) -> threading.Barrier:
    """Block the first capacity probe of each thread until both arrive.

    Patching the instance probe (not the ledger) keeps this test meaningful on
    both the audited code and the fix: it only widens the window between the
    quota check and the write.
    """
    gate = threading.Barrier(2)
    original = store._check_capacity
    local = threading.local()

    def probe(size: int) -> None:
        original(size)
        if not getattr(local, "waited", False):
            local.waited = True
            try:
                gate.wait(timeout=10)
            except threading.BrokenBarrierError:
                pass

    store._check_capacity = probe
    return gate


def _temp_files(store: ObjectStore) -> list[Path]:
    prefix = objects_module.TEMP_PREFIX
    return [path for path in store.root.rglob(f"{prefix}*") if path.is_file()]


def _asset_count(container) -> int:
    with container.db.connect() as connection:
        return connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]


def _import(client, key: str, data: bytes = PAYLOAD):
    return client.post(
        "/v1/assets",
        params={"project_id": "demo", "filename": "note.png"},
        headers={
            **OPERATOR,
            "Idempotency-Key": key,
            "Content-Type": "application/octet-stream",
        },
        content=data,
    )


# -- object placement -------------------------------------------------------


def test_concurrent_put_bytes_share_one_capacity_ledger(tmp_path: Path) -> None:
    # Only one of the two identical objects fits in the budget.
    limit = 2 * SIZE - 1
    store = _store(tmp_path, limit)
    _rendezvous(store)
    stored: list = []
    rejected: list[StorageError] = []

    def writer() -> None:
        try:
            stored.append(store.put_bytes(PAYLOAD))
        except StorageError as exc:
            rejected.append(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(writer) for _ in range(2)]:
            future.result(timeout=30)

    assert len(stored) == 1
    assert [exc.code for exc in rejected] == ["DISK_FULL"]
    assert store.usage() <= limit
    assert _temp_files(store) == []


def test_failed_placement_returns_the_reservation(tmp_path: Path, monkeypatch) -> None:
    limit = 2 * SIZE
    store = _store(tmp_path, limit)
    original = store._finalise_temp

    def broken(*_args, **_kwargs):
        raise StorageError("DISK_FULL", "The data filesystem is full")

    monkeypatch.setattr(store, "_finalise_temp", broken)
    with pytest.raises(StorageError) as excinfo:
        store.put_bytes(PAYLOAD)
    assert excinfo.value.code == "DISK_FULL"
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []

    monkeypatch.setattr(store, "_finalise_temp", original)
    stored = store.put_bytes(PAYLOAD)
    assert stored.bytes == SIZE
    assert store.usage() <= limit


def test_a_written_temp_stays_reserved_until_the_rename(tmp_path: Path) -> None:
    """S05: a temp copy is charged to the ledger, not to the capacity walk."""
    store = _store(tmp_path, 2 * SIZE)
    observed: dict[str, tuple[int, int]] = {}
    finalise = store._finalise_temp

    def observe(temp, target, **kwargs):
        observed["before"] = (store.usage(), store.reserved_bytes)
        finalise(temp, target, **kwargs)
        observed["after"] = (store.usage(), store.reserved_bytes)

    store._finalise_temp = observe
    store.put_bytes(PAYLOAD)

    # Under the temp name the bytes live in the reservation, so a concurrent
    # walk cannot count them twice or lose them when the name changes.
    assert observed["before"] == (0, SIZE)
    assert observed["after"] == (SIZE, 0)
    assert store.usage() == SIZE
    assert store.reserved_bytes == 0


def test_rename_during_the_capacity_scan_cannot_over_commit(tmp_path: Path) -> None:
    """S05: the audit's synchronised rename/scan barrier.

    Writer A owns a temp copy of one PNG and writer B passes the cheap
    precheck before A starts writing.  B then walks the store while A renames
    the temp, so the walk can no longer see the old name.  The bytes must stay
    charged to A's reservation until the rename settles; otherwise both
    writers save and the store ends at 158 bytes against a 157 byte cap.
    """
    limit = 2 * SIZE - 1
    store = _store(tmp_path, limit)
    first_before_write = threading.Event()
    second_prechecked = threading.Event()
    first_pre_rename = threading.Event()
    scan_seen = threading.Event()
    scanning_temp = threading.Event()
    temporary: list[Path] = []
    real_finalise = store._finalise_temp
    real_check = store._check_capacity
    real_usage = store.usage
    real_write = objects_module._write_all
    real_lstat = os.lstat
    local = threading.local()

    def pause_first_write(fd, data):
        if not first_before_write.is_set():
            first_before_write.set()
            assert second_prechecked.wait(5)
        real_write(fd, data)

    def gate_second_precheck(size: int) -> None:
        real_check(size)
        if first_before_write.is_set() and not getattr(local, "gated", False):
            local.gated = True
            second_prechecked.set()
            assert first_pre_rename.wait(5)

    def pause_first_rename(temp, target, **kwargs):
        if not temporary:
            temporary.append(temp)
            first_pre_rename.set()
            assert scan_seen.wait(5)
            real_finalise(temp, target, **kwargs)
        else:
            real_finalise(temp, target, **kwargs)

    def scan() -> int:
        total = real_usage()
        if getattr(local, "gated", False) and not getattr(local, "scanned", False):
            local.scanned = True
            scan_seen.set()
        return total

    def stat_during_rename(path, *args, **kwargs):
        # The walk reached the temp name; hold the lookup until the rename has
        # removed it, exactly as the audit synchronised the two threads.
        if temporary and Path(path) == temporary[0] and not scanning_temp.is_set():
            scanning_temp.set()
            scan_seen.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    real_lstat(path)
                except OSError:
                    break
                time.sleep(0.005)
        return real_lstat(path, *args, **kwargs)

    store._finalise_temp = pause_first_rename
    store._check_capacity = gate_second_precheck
    store.usage = scan
    saved: list = []
    rejected: list[StorageError] = []

    def writer() -> None:
        try:
            saved.append(store.put_bytes(PAYLOAD))
        except StorageError as exc:
            rejected.append(exc)

    with (
        patch("studio.storage.objects._write_all", side_effect=pause_first_write),
        patch("studio.storage.objects.os.lstat", side_effect=stat_during_rename),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = pool.submit(writer)
        assert first_before_write.wait(5)
        second = pool.submit(writer)
        first.result(timeout=30)
        second.result(timeout=30)

    # Exactly one placement fits: the second writer is refused, never both.
    assert len(saved) == 1, saved
    assert [exc.code for exc in rejected] == ["DISK_FULL"]
    assert store.usage() <= limit
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []


def test_worker_staging_bytes_consume_budget_before_collect(tmp_path: Path) -> None:
    """S05: bytes a worker writes into its staging tree are already budget."""
    limit = SIZE + SIZE // 2
    store = _store(tmp_path, limit)
    staging = store.new_staging("worker-write-fence")
    (staging / "out.png").write_bytes(PAYLOAD)

    # The worker wrote without a reservation, but the walk still charges it.
    assert store.usage() == SIZE
    with pytest.raises(StorageError) as excinfo:
        store.put_bytes(PAYLOAD)
    assert excinfo.value.code == "DISK_FULL"

    candidate = ArtifactCandidate(
        relative_path="out.png",
        role="source",
        format="png",
        media_type="image/png",
        preview_kind=None,
        parent_paths=(),
        metadata={},
    )
    # Collecting needs the staging copy *and* the placed object at once.
    with pytest.raises(StorageError) as excinfo:
        store.collect([candidate], staging)
    assert excinfo.value.code == "DISK_FULL"
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []


def test_failed_collect_returns_the_reservation_and_leaves_no_temp(tmp_path: Path) -> None:
    limit = 4 * SIZE
    store = _store(tmp_path, limit)
    staging = store.new_staging("failed-collect-fence")
    (staging / "one.png").write_bytes(PAYLOAD)
    (staging / "two.png").write_bytes(PAYLOAD)
    candidates = [
        ArtifactCandidate(
            relative_path=name,
            role="source",
            format="png",
            media_type="image/png",
            preview_kind=None,
            parent_paths=(),
            metadata={},
        )
        for name in ("one.png", "two.png")
    ]
    finalise = store._finalise_temp
    calls = {"count": 0}

    def fail_second(temp, target, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise StorageError("DISK_FULL", "The data filesystem is full")
        finalise(temp, target, **kwargs)

    store._finalise_temp = fail_second
    with pytest.raises(StorageError) as excinfo:
        store.collect(candidates, staging)
    assert excinfo.value.code == "DISK_FULL"
    # The first placement was discarded and the whole reservation returned.
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []
    assert [path for path in store.objects_dir.rglob("*") if path.is_file()] == []


def test_collect_and_upload_share_the_reservation(tmp_path: Path) -> None:
    # Staging already holds SIZE.  Either a collection (one more SIZE) or an
    # upload (incoming SIZE plus object SIZE) can finish, but both together
    # would need 4*SIZE, so exactly one may commit at a 3*SIZE budget.
    limit = 3 * SIZE
    store = _store(tmp_path, limit)
    staging = store.new_staging("mixed-fence")
    (staging / "out.png").write_bytes(PAYLOAD)
    candidate = ArtifactCandidate(
        relative_path="out.png",
        role="source",
        format="png",
        media_type="image/png",
        preview_kind=None,
        parent_paths=(),
        metadata={},
    )
    _rendezvous(store)
    outcomes: list[str] = []

    def collect() -> None:
        try:
            store.collect([candidate], staging)
            outcomes.append("collect")
        except StorageError as exc:
            assert exc.code == "DISK_FULL"
            outcomes.append("collect-rejected")

    def upload() -> None:
        try:
            path, descriptor = store.new_upload_temp(SIZE)
            try:
                with os.fdopen(descriptor, "wb") as writer:
                    writer.write(PAYLOAD)
                    writer.flush()
                    store.commit_upload_bytes(path, SIZE)
                store.put_file(path)
                outcomes.append("upload")
            finally:
                store.discard_upload(path)
        except StorageError as exc:
            assert exc.code == "DISK_FULL"
            outcomes.append("upload-rejected")

    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(collect), pool.submit(upload)]:
            future.result(timeout=30)

    # Staging already holds one copy; a collection needs a second, while an
    # upload needs incoming plus object bytes.  Both may complete if they
    # serialise (the upload temp is transient), so the invariant is that the
    # ledger never exceeds the budget and at least one writer succeeds.
    assert outcomes
    assert set(outcomes) <= {
        "collect",
        "collect-rejected",
        "upload",
        "upload-rejected",
    }
    assert "collect" in outcomes or "upload" in outcomes
    assert store.usage() <= limit
    assert _temp_files(store) == []
    assert store.reserved_bytes == 0


def test_mixed_upload_and_generation_share_the_budget(tmp_path: Path) -> None:
    """S05: a normal import and a normal job settle exactly, never over cap."""
    limit = 8 * SIZE
    config = {"limits": {"store_bytes": limit + 1, "reserve_bytes": 1}}
    with core_app(tmp_path, config=config) as (client, container):
        imported = _import(client, "mixed-upload-0001")
        assert imported.status_code == 201, imported.text

        accepted = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "mixed-generation-0001"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "mixed"},
            },
        )
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]

        async def drive() -> None:
            await container.dispatcher.tick()
            await container.dispatcher.drain()

        asyncio.run(drive())

        document = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()
        assert document["state"] == "SUCCEEDED", document
        assert document["artifact_ids"]
        assert container.objects.usage() <= limit
        assert container.objects.reserved_bytes == 0
        assert _temp_files(container.objects) == []
        assert list(container.objects.incoming_dir.iterdir()) == []

        content = client.get(
            f"/v1/assets/{imported.json()['id']}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content == PAYLOAD


# -- private inputs ---------------------------------------------------------


def test_private_inputs_hold_capacity_until_cleanup(tmp_path: Path) -> None:
    limit = 2 * SIZE
    store = _store(tmp_path, limit)
    stored = store.put_bytes(PAYLOAD)
    fence = "input-hold-01"
    store.new_staging(fence)
    asset_id = str(uuid.uuid4())

    copies = store.private_inputs(fence, {asset_id: stored.path})
    assert copies[asset_id].read_bytes() == PAYLOAD

    with pytest.raises(StorageError) as excinfo:
        store.put_bytes(PAYLOAD)
    assert excinfo.value.code == "DISK_FULL"
    assert _temp_files(store) == []

    store.cleanup_inputs(fence)
    assert store.reserved_bytes == 0
    assert store.usage() <= SIZE
    assert store.put_bytes(PAYLOAD).bytes == SIZE


# -- upload intake ----------------------------------------------------------


@pytest.mark.asyncio
async def test_declared_upload_over_the_budget_is_rejected_before_receiving(
    tmp_path: Path,
) -> None:
    config = {"limits": {"store_bytes": SIZE, "reserve_bytes": 1}}
    with core_app(tmp_path, config=config) as (_client, container):
        request = FakeRequest([PAYLOAD], headers={"content-length": str(SIZE)})
        with pytest.raises(ApiError) as excinfo:
            await _receive_upload(request, container)
        assert (excinfo.value.status, excinfo.value.code) == (503, "DISK_FULL")
        # The body is never read once the store cannot hold it.
        assert request.pulled == []
        assert list(container.objects.incoming_dir.iterdir()) == []
        assert container.objects.reserved_bytes == 0


@pytest.mark.asyncio
async def test_chunked_upload_over_the_budget_is_rejected_while_receiving(
    tmp_path: Path,
) -> None:
    config = {"limits": {"store_bytes": SIZE, "reserve_bytes": 1}}
    with core_app(tmp_path, config=config) as (_client, container):
        request = FakeRequest([PAYLOAD[:16], PAYLOAD[16:]])
        with pytest.raises(ApiError) as excinfo:
            await _receive_upload(request, container)
        assert (excinfo.value.status, excinfo.value.code) == (503, "DISK_FULL")
        assert list(container.objects.incoming_dir.iterdir()) == []
        assert container.objects.reserved_bytes == 0
        assert container.objects.usage() == 0


def _assert_no_over_commit(responses, container, limit: int) -> None:
    codes = [response.status_code for response in responses]
    assert set(codes) <= {201, 503}, codes
    # Concurrent uploads may all be refused, but they can never both be stored.
    assert codes.count(201) <= 1, codes
    assert 503 in codes, codes
    for response in responses:
        if response.status_code == 503:
            assert response.json()["code"] == "DISK_FULL"
            assert response.headers.get("retry-after")
    assert container.objects.usage() <= limit
    assert container.objects.reserved_bytes == 0
    assert _asset_count(container) == codes.count(201)
    assert list(container.objects.incoming_dir.iterdir()) == []
    assert _temp_files(container.objects) == []


def test_concurrent_declared_uploads_never_exceed_the_budget(tmp_path: Path) -> None:
    # One upload holds the incoming copy plus the placed object (2S).
    limit = 2 * SIZE
    config = {"limits": {"store_bytes": limit + 1, "reserve_bytes": 1}}
    with core_app(tmp_path, config=config) as (client, container):
        _rendezvous(container.objects)

        def upload(index: int):
            return _import(client, f"concurrent-declared-{index}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [
                future.result(timeout=30)
                for future in [pool.submit(upload, index) for index in (0, 1)]
            ]

        _assert_no_over_commit(responses, container, limit)


def test_concurrent_chunked_uploads_never_exceed_the_budget(tmp_path: Path) -> None:
    limit = 2 * SIZE
    config = {"limits": {"store_bytes": limit + 1, "reserve_bytes": 1}}
    with core_app(tmp_path, config=config) as (client, container):
        _rendezvous(container.objects)

        def body():
            yield PAYLOAD[:20]
            yield PAYLOAD[20:]

        def upload(index: int):
            return client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "note.png"},
                headers={
                    **OPERATOR,
                    "Idempotency-Key": f"concurrent-chunked-{index}",
                    "Content-Type": "application/octet-stream",
                },
                content=body(),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [
                future.result(timeout=30)
                for future in [pool.submit(upload, index) for index in (0, 1)]
            ]

        _assert_no_over_commit(responses, container, limit)


@pytest.mark.parametrize("chunked", [False, True])
def test_second_upload_over_the_remaining_budget_returns_503(
    tmp_path: Path, chunked: bool
) -> None:
    # After one asset exists the remaining budget holds the next incoming copy
    # but not the placed object, so the second import must be refused.
    limit = 2 * SIZE
    config = {"limits": {"store_bytes": limit + 1, "reserve_bytes": 1}}
    with core_app(tmp_path, config=config) as (client, container):
        first = _import(client, "capacity-first-01")
        assert first.status_code == 201, first.text

        if chunked:
            second = client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "note.png"},
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "capacity-second-01",
                    "Content-Type": "application/octet-stream",
                },
                content=iter([PAYLOAD[:20], PAYLOAD[20:]]),
            )
        else:
            second = _import(client, "capacity-second-01")

        assert second.status_code == 503, second.text
        assert second.json()["code"] == "DISK_FULL"
        assert second.headers.get("retry-after")
        assert _asset_count(container) == 1
        assert container.objects.usage() <= limit
        assert list(container.objects.incoming_dir.iterdir()) == []
        assert _temp_files(container.objects) == []
        content = client.get(f"/v1/assets/{first.json()['id']}/content", headers=OPERATOR)
        assert content.status_code == 200
        assert content.content == PAYLOAD


# -- recovery ---------------------------------------------------------------


def test_cleanup_removes_a_read_only_native_fence(tmp_path: Path) -> None:
    """A native fence left read-only is still reclaimed by Core cleanup."""
    store = _store(tmp_path, 64)
    staging = store.new_staging("readonly-cleanup")
    (staging / "fragment.bin").write_bytes(b"x" * 48)
    os.chmod(staging, 0o500)
    try:
        assert store.cleanup_all_staging() == 1
        assert not staging.exists()
        assert store.usage() == 0
        assert store.reserved_bytes == 0
    finally:
        if staging.exists():
            os.chmod(staging, 0o700)


def test_restart_reclaims_incoming_and_staging_and_clears_reservations(
    tmp_path: Path,
) -> None:
    limit = 4 * SIZE
    store = _store(tmp_path, limit)
    upload_path, descriptor = store.new_upload_temp(SIZE)
    os.write(descriptor, PAYLOAD)
    os.close(descriptor)
    store.commit_upload_bytes(upload_path, SIZE)

    fence = "restart-fence"
    store.new_staging(fence)
    stored = store.put_bytes(PAYLOAD)
    store.private_inputs(fence, {str(uuid.uuid4()): stored.path})
    assert store.usage() == 3 * SIZE

    restarted = _store(tmp_path, limit)
    summary = restarted.recover_orphans({stored.key})
    assert summary["incoming_removed"] == 1
    assert restarted.cleanup_all_staging() == 1
    assert restarted.reserved_bytes == 0
    assert restarted.usage() == SIZE
    assert stored.path.exists()

    # The reclaimed space is usable again without a stale reservation.
    assert restarted.put_bytes(PAYLOAD).bytes == SIZE
    assert restarted.usage() == 2 * SIZE


# -- T02: adapter staging is budgeted before the write -----------------------


class _Lost(Exception):
    """Stand-in for W1's ``StoreOwnershipLost``."""


class _Ownership:
    def __init__(self) -> None:
        self.calls = 0
        self.lost = False

    def require(self) -> None:
        self.calls += 1
        if self.lost:
            raise _Lost("the store was handed over")


class _WritingRuntime(FakeRuntime):
    """FakeRuntime plus jobs that write through ``write_artifact``."""

    def __init__(self) -> None:
        super().__init__()
        self.oversize: set[str] = set()
        self.oversize_bytes = 0
        self.write_then_fail: set[str] = set()
        self.write_then_hold: set[str] = set()
        self.hold_next = False
        self.gates: dict[str, bool] = {}
        self.samples: list[tuple[str, int, int]] = []
        self.observer = None

    def _record(self, plan) -> None:
        self.gates[plan.job_id] = staging_limit(plan.staging) is not None

    def _observe(self, job_id: str, label: str) -> None:
        if self.observer is not None:
            usage, reserved = self.observer()
            self.samples.append((label, usage, reserved))

    async def execute(self, plan, emit):
        if plan.job_id in self.oversize:
            self._record(plan)
            self._observe(plan.job_id, "before")
            write_artifact(plan.staging, "oversized.bin", b"x" * self.oversize_bytes)
            self._observe(plan.job_id, "after")
        if plan.job_id in self.write_then_fail:
            self._record(plan)
            write_artifact(plan.staging, "out.png", fixtures.png_checkerboard())
            raise RuntimeFault("UPSTREAM_ERROR", "scripted failure")
        if plan.job_id in self.write_then_hold or self.hold_next:
            self._record(plan)
            write_artifact(plan.staging, "out.png", fixtures.png_checkerboard())
            self.entered_event(plan.job_id).set()
            await self._pause(plan)
        return await super().execute(plan, emit)


def test_audit_case_rejects_mock_output_before_it_reaches_staging(
    tmp_path: Path, monkeypatch
) -> None:
    """T02: cap 100 B, reserve 1 B, a normal mock-image job fails before writing."""
    import studio.backends.mock as mock_module

    with _real_mock_app(tmp_path, store_bytes=101, reserve_bytes=1) as (client, container):
        observed: list[tuple[str, int, int]] = []
        real = mock_module.write_artifact

        def spy(staging, relative_path, data):
            observed.append(
                ("before", container.objects.usage(), container.objects.reserved_bytes)
            )
            path = real(staging, relative_path, data)
            observed.append(
                ("after", container.objects.usage(), container.objects.reserved_bytes)
            )
            return path

        monkeypatch.setattr(mock_module, "write_artifact", spy)
        with _capacity_sampler(container.objects) as peak:
            accepted = submit_ok(client, OPERATOR, "t02-audit-staging-budget")
            final = wait_terminal(client, OPERATOR, accepted["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "DISK_FULL", final
        assert final["artifact_ids"] == []
        # The adapter asked to write exactly once and the gate refused before
        # the file existed; the audited code wrote 255 B first and only then
        # noticed at collection.
        assert observed == [("before", 0, 0)], observed
        assert max(usage + reserved for _, usage, reserved in observed) <= 100
        assert peak["value"] <= 100, peak
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []
        assert [path for path in container.objects.objects_dir.rglob("*") if path.is_file()] == []


def test_exact_fit_staging_write_settles_to_the_budget(tmp_path: Path) -> None:
    """T02: a write that exactly fills the budget succeeds and settles exactly."""
    store = _store(tmp_path, 101, reserve_bytes=1)
    staging = store.new_staging("exact-fit")
    assert staging_limit(staging) is not None

    payload = b"a" * 100
    path = write_artifact(staging, "out.bin", payload)
    assert path.read_bytes() == payload
    assert store.usage() == 100
    assert store.reserved_bytes == 0
    assert store.capacity_used() == 100
    assert _temp_files(store) == []

    # One more byte is refused before it exists, and the settled byte stays.
    with pytest.raises(RuntimeFault) as excinfo:
        write_artifact(staging, "extra.bin", b"b")
    assert excinfo.value.code == "DISK_FULL"
    assert store.usage() == 100
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []
    assert not (staging / "extra.bin").exists()

    store.cleanup_staging("exact-fit")
    assert store.usage() == 0
    assert store.reserved_bytes == 0
    assert list(store.staging_dir.iterdir()) == []
    # Without a registered gate (fake plans) the helper is a no-op.
    with staging_write(tmp_path / "no-gate", 5) as pending:
        assert pending is None


def test_mock_generation_exactly_fitting_staging_and_placement_succeeds(
    tmp_path: Path, monkeypatch
) -> None:
    """T02: mock-image total 255 B; 510 B covers staging plus the placement copy."""
    import studio.backends.mock as mock_module

    gated: list[bool] = []
    real = mock_module.write_artifact

    def spy(staging, relative_path, data):
        gated.append(staging_limit(staging) is not None)
        return real(staging, relative_path, data)

    monkeypatch.setattr(mock_module, "write_artifact", spy)
    with _real_mock_app(tmp_path, store_bytes=511, reserve_bytes=1) as (client, container):
        with _capacity_sampler(container.objects) as peak:
            accepted = submit_ok(client, OPERATOR, "t02-exact-fit-job")
            final = wait_terminal(client, OPERATOR, accepted["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert gated and all(gated), gated
        assert peak["value"] <= 510, peak
        assert container.objects.usage() == 255
        assert container.objects.reserved_bytes == 0
        assert container.objects.capacity_used() == 255
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []


def test_fixture_write_over_budget_leaves_no_fragment_and_the_next_job_runs(
    tmp_path: Path,
) -> None:
    """T02: an over-budget ``write_artifact`` is DISK_FULL with nothing left."""
    runtime = _WritingRuntime()
    budget = 400
    config = {"limits": {"store_bytes": budget + 1, "reserve_bytes": 1}}
    with core_app(tmp_path, runtime=runtime, config=config) as (client, container):
        runtime.oversize_bytes = budget + 1
        runtime.observer = lambda: (
            container.objects.usage(),
            container.objects.reserved_bytes,
        )
        oversized = _submit_job(client, "t02-oversized-output")["id"]
        runtime.oversize.add(oversized)
        asyncio.run(_drive(container))

        document = client.get(f"/v1/jobs/{oversized}", headers=OPERATOR).json()
        assert document["state"] == "FAILED", document
        assert document["error"]["code"] == "DISK_FULL", document
        assert document["artifact_ids"] == []
        # The staging directory had a gate and the oversized write was refused
        # before a byte was created; the audited code wrote the file first.
        assert runtime.gates[oversized] is True
        assert runtime.samples == [("before", 0, 0)], runtime.samples
        assert max(usage + reserved for _, usage, reserved in runtime.samples) <= budget
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []
        assert [path for path in container.objects.objects_dir.rglob("*") if path.is_file()] == []

        # Cleanup returned the reservation: a normal job fits again.
        normal = _submit_job(client, "t02-after-oversized")["id"]
        asyncio.run(_drive(container))
        after = client.get(f"/v1/jobs/{normal}", headers=OPERATOR).json()
        assert after["state"] == "SUCCEEDED", after
        assert after["artifact_ids"]
        assert container.objects.reserved_bytes == 0
        assert _temp_files(container.objects) == []


def test_failed_execution_returns_the_staging_budget(tmp_path: Path) -> None:
    runtime = _WritingRuntime()
    budget = 400
    config = {"limits": {"store_bytes": budget + 1, "reserve_bytes": 1}}
    with core_app(tmp_path, runtime=runtime, config=config) as (client, container):
        failed = _submit_job(client, "t02-write-then-fail")["id"]
        runtime.write_then_fail.add(failed)
        asyncio.run(_drive(container))

        document = client.get(f"/v1/jobs/{failed}", headers=OPERATOR).json()
        assert document["state"] == "FAILED", document
        assert document["error"]["code"] == "UPSTREAM_ERROR", document
        assert runtime.gates[failed] is True
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []


def test_cancelled_execution_returns_the_staging_budget(tmp_path: Path) -> None:
    runtime = _WritingRuntime()
    budget = 400
    config = {"limits": {"store_bytes": budget + 1, "reserve_bytes": 1}}
    with core_app(
        tmp_path, runtime=runtime, config=config, start_dispatcher=True
    ) as (client, container):
        # Arm the runtime before the submission: the live dispatcher may claim
        # the job as soon as the 202 returns.
        runtime.hold_next = True
        job_id = _submit_job(client, "t02-write-then-cancel")["id"]
        deadline = time.monotonic() + 15
        while not runtime.entered_event(job_id).is_set():
            assert time.monotonic() < deadline, "the runtime never wrote staging"
            time.sleep(0.01)
        assert container.objects.usage() > 0

        cancelled = client.post(f"/v1/jobs/{job_id}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200, cancelled.text
        final = wait_terminal(client, OPERATOR, job_id)
        assert final["state"] == "CANCELLED", final
        assert runtime.gates[job_id] is True
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []


def test_restart_reclaims_staged_output_and_accepts_a_new_fence(tmp_path: Path) -> None:
    settings = LimitsSettings(
        store_bytes=201,
        reserve_bytes=1,
        max_artifacts=4,
        max_job_bytes=1024 * 1024,
    )
    store = ObjectStore(tmp_path, settings)
    store.ensure_layout()
    staging = store.new_staging("restart-staged")
    assert staging_limit(staging) is not None
    write_artifact(staging, "out.bin", b"a" * 100)
    assert store.usage() == 100

    restarted = ObjectStore(tmp_path, settings)
    restarted.ensure_layout()
    restarted.recover_orphans(set())
    assert restarted.cleanup_all_staging() == 1
    assert restarted.usage() == 0
    assert restarted.reserved_bytes == 0
    assert list(restarted.staging_dir.iterdir()) == []
    assert _temp_files(restarted) == []
    # The retired fence's gate is gone; a fresh fence gets its own.
    assert staging_limit(staging) is None

    fresh = restarted.new_staging("restart-fresh")
    write_artifact(fresh, "out.bin", b"a" * 100)
    assert restarted.usage() == 100
    assert restarted.reserved_bytes == 0
    restarted.cleanup_staging("restart-fresh")
    assert restarted.usage() == 0


def test_concurrent_upload_and_mock_generation_stay_within_budget(
    tmp_path: Path, monkeypatch
) -> None:
    # Generation peak 510 B (staging + placement) plus an upload's 158 B
    # (intake + placement) fits with slack, so neither is refused spuriously.
    import studio.backends.mock as mock_module

    budget = 732
    gated: list[bool] = []
    real = mock_module.write_artifact

    def spy(staging, relative_path, data):
        gated.append(staging_limit(staging) is not None)
        return real(staging, relative_path, data)

    monkeypatch.setattr(mock_module, "write_artifact", spy)
    with _real_mock_app(tmp_path, store_bytes=budget + 1, reserve_bytes=1) as (
        client,
        container,
    ):
        with _capacity_sampler(container.objects) as peak:
            with ThreadPoolExecutor(max_workers=2) as pool:
                upload = pool.submit(_import, client, "t02-mixed-upload")
                job = _submit_job(client, "t02-mixed-generation")
                final = wait_terminal(client, OPERATOR, job["id"])
                response = upload.result(timeout=30)

        assert response.status_code == 201, response.text
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert gated and all(gated), gated
        assert peak["value"] <= budget, peak
        assert container.objects.reserved_bytes == 0
        assert _temp_files(container.objects) == []
        assert list(container.objects.incoming_dir.iterdir()) == []
        assert container.objects.usage() <= budget


def test_private_inputs_and_staged_output_share_the_budget(tmp_path: Path) -> None:
    limit = 2 * SIZE
    store = _store(tmp_path, limit)
    stored = store.put_bytes(PAYLOAD)
    fence = "gate-input-01"
    staging = store.new_staging(fence)
    store.private_inputs(fence, {str(uuid.uuid4()): stored.path})
    assert store.usage() == 2 * SIZE

    with pytest.raises(RuntimeFault) as excinfo:
        write_artifact(staging, "out.png", b"x")
    assert excinfo.value.code == "DISK_FULL"
    assert store.usage() == 2 * SIZE
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []

    store.cleanup_inputs(fence)
    write_artifact(staging, "out.png", b"x" * SIZE)
    assert store.usage() == 2 * SIZE
    assert store.reserved_bytes == 0
    store.cleanup_staging(fence)
    assert store.usage() == SIZE


def test_ownership_hook_guards_staging_and_placement(tmp_path: Path) -> None:
    store = _store(tmp_path, 4 * SIZE)
    ownership = _Ownership()
    store.ownership = ownership
    staging = store.new_staging("ownership-fence")

    write_artifact(staging, "out.png", PAYLOAD)
    assert ownership.calls > 0
    assert store.usage() == SIZE

    ownership.lost = True
    with pytest.raises(_Lost):
        write_artifact(staging, "more.png", PAYLOAD)
    assert store.usage() == SIZE
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []
    with pytest.raises(_Lost):
        store.put_bytes(PAYLOAD)
    with pytest.raises(_Lost):
        store.private_inputs("ownership-fence", {str(uuid.uuid4()): store.object_path("0" * 36)})
    # Cleanup stays allowed after ownership is gone.
    store.cleanup_staging("ownership-fence")
    assert store.usage() == 0
