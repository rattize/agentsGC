"""CS-08/CS-12: stable handles, private inputs and physical reclamation."""

from __future__ import annotations

import os
import time
import uuid

import pytest

from studio.api import fixtures
from studio.contracts.runtime import ArtifactCandidate
from studio.core.config import LimitsSettings
from studio.storage import objects as objects_module
from studio.storage.objects import ObjectStore, StorageError
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container, core_app

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
MODEL = {"id": "mock-image", "version": "1"}


def _candidate(path: str, **overrides) -> ArtifactCandidate:
    values = {
        "relative_path": path,
        "role": "source",
        "format": "png",
        "media_type": "image/png",
        "preview_kind": None,
        "parent_paths": (),
        "metadata": {},
    }
    values.update(overrides)
    return ArtifactCandidate(**values)


def _store(tmp_path, **kwargs) -> ObjectStore:
    store = ObjectStore(tmp_path, LimitsSettings(), **kwargs)
    store.ensure_layout()
    return store


async def _run(container) -> None:
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    await container.dispatcher.close()


def _import_png(client, key: str = "reclaim-key-0001") -> dict:
    response = client.post(
        "/v1/assets",
        params={"project_id": "demo", "filename": "note.png"},
        headers={
            **OPERATOR,
            "Idempotency-Key": key,
            "Content-Type": "application/octet-stream",
        },
        content=fixtures.png_checkerboard(),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _storage_path(container, asset_id: str):
    with container.db.connect() as connection:
        key = connection.execute(
            "SELECT storage_key FROM assets WHERE id = ?", (asset_id,)
        ).fetchone()["storage_key"]
    return container.objects.object_path(key)


def test_collect_rejects_intermediate_symlink(tmp_path) -> None:
    store = _store(tmp_path)
    staging = store.new_staging("symlink-dir")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "out.png").write_bytes(fixtures.png_checkerboard())
    (staging / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("link/out.png")], staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"


def test_fsync_failure_after_rename_leaves_no_unregistered_object(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    staging = store.new_staging("fsync-dir")
    (staging / "out.png").write_bytes(fixtures.png_checkerboard())

    def broken(_path):
        raise OSError(5, "fsync failed")

    monkeypatch.setattr(objects_module, "_fsync_dir", broken)
    with pytest.raises(StorageError):
        store.collect([_candidate("out.png")], staging)
    assert [path for path in store.objects_dir.rglob("*") if path.is_file()] == []


def test_collect_rejects_an_inode_swap_after_open(tmp_path, monkeypatch) -> None:
    store = _store(tmp_path)
    staging = store.new_staging("swap-fence")
    original = fixtures.png_checkerboard(cell=2)
    replacement = fixtures.png_checkerboard(cell=3)
    (staging / "out.png").write_bytes(original)
    real = store._copy_fd_to_temp

    def swap_then_copy(source_fd, expected_bytes, *args, **kwargs):
        temp_path = staging / "replacement.png"
        temp_path.write_bytes(replacement)
        os.replace(temp_path, staging / "out.png")
        return real(source_fd, expected_bytes, *args, **kwargs)

    monkeypatch.setattr(store, "_copy_fd_to_temp", swap_then_copy)
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("out.png")], staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"
    assert [path for path in store.objects_dir.rglob("*") if path.is_file()] == []


def test_private_inputs_are_read_only_copies(tmp_path) -> None:
    store = _store(tmp_path)
    stored = store.put_bytes(fixtures.png_checkerboard())
    fence = "input-fence-01"
    store.new_staging(fence)
    asset_id = str(uuid.uuid4())
    copies = store.private_inputs(fence, {asset_id: stored.path})
    copy = copies[asset_id]
    assert copy.read_bytes() == fixtures.png_checkerboard()
    assert (copy.stat().st_mode & 0o777) == 0o400
    assert copy != stored.path
    stored.path.write_bytes(b"changed")
    assert copy.read_bytes() == fixtures.png_checkerboard()
    store.cleanup_inputs(fence)
    assert not copy.exists()


def test_delete_unlinks_the_object_and_frees_capacity(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        asset = _import_png(client)
        path = _storage_path(container, asset["id"])
        before = container.objects.usage()
        assert path.exists()
        assert client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR).status_code == 204
        assert not path.exists()
        assert container.objects.usage() < before


def test_delete_while_streaming_keeps_the_open_bytes(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        asset = _import_png(client, "stream-delete-01")
        operator = container.settings.principal("operator")
        info = container.assets.open_content(operator, asset["id"])
        try:
            assert client.delete(
                f"/v1/assets/{asset['id']}", headers=OPERATOR
            ).status_code == 204
            assert info.path.exists()
            os.lseek(info.fd, 0, os.SEEK_SET)
            assert os.read(info.fd, len(fixtures.png_checkerboard())) == fixtures.png_checkerboard()
        finally:
            container.assets.release_content(info)
        assert not info.path.exists()


def test_pending_delete_is_retried_at_startup(tmp_path) -> None:
    store = _store(tmp_path)
    stored = store.put_bytes(b"retry-delete")
    descriptor = store.open_object(stored.key)
    store.reclaim(stored.key)
    assert (store.pending_dir / stored.key).exists()
    assert stored.path.exists()

    restarted = _store(tmp_path)
    summary = restarted.recover_orphans({stored.key})
    assert summary["reclaimed"] == 1
    assert not stored.path.exists()
    assert not (restarted.pending_dir / stored.key).exists()
    store.release_object(stored.key, descriptor)


def test_quarantine_retention_is_bounded(tmp_path) -> None:
    store = _store(tmp_path, quarantine_max_bytes=5, quarantine_max_age_seconds=1000)
    old = store.quarantine_dir / "old.bin"
    new = store.quarantine_dir / "new.bin"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    now = time.time()
    os.utime(old, (now - 100, now - 100))
    os.utime(new, (now, now))
    assert store._enforce_quarantine() == 1
    assert not old.exists()
    assert new.exists()

    aged = _store(tmp_path / "aged", quarantine_max_bytes=100, quarantine_max_age_seconds=1)
    stale = aged.quarantine_dir / "stale.bin"
    stale.write_bytes(b"stale")
    os.utime(stale, (now - 100, now - 100))
    assert aged._enforce_quarantine() == 1
    assert not stale.exists()


def test_deleted_preview_is_removed_from_inspection(tmp_path) -> None:
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": "preview"}},
        "preview-delete-01",
    )
    import asyncio

    asyncio.run(_run(container))
    assets = container.assets.artifacts_for_job(job["id"])
    source = next(asset for asset in assets if asset["role"] == "source")
    preview = next(asset for asset in assets if asset["role"] == "preview")
    assert any(
        item["asset_id"] == preview["id"]
        for item in container.assets.inspection(principal, source["id"])["previews"]
    )
    container.assets.delete(principal, preview["id"])
    remaining = container.assets.inspection(principal, source["id"])["previews"]
    assert all(item["asset_id"] != preview["id"] for item in remaining)
