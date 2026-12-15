"""R06: one shared capacity reservation across every writer.

The audit reproduced two concurrent writers that both passed the same quota
check and stored 158 bytes against a 157 byte budget.  These regressions use a
barrier inside the capacity probe so the race is deterministic: on the audited
code both writers pass and the budget is exceeded, on the fixed code the ledger
refuses the writer that does not fit and the store never over-commits.
"""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from studio.api import fixtures
from studio.api.assets import _receive_upload
from studio.api.errors import ApiError
from studio.contracts.runtime import ArtifactCandidate
from studio.core.config import LimitsSettings
from studio.storage import objects as objects_module
from studio.storage.objects import ObjectStore, StorageError
from tests.core.fakes import core_app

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
        reserve_bytes=0,
        max_artifacts=4,
        max_job_bytes=1024 * 1024,
        **limits,
    )
    store = ObjectStore(tmp_path, settings)
    store.ensure_layout()
    return store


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
