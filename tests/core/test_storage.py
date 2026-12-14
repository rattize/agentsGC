"""A09/A10: private object storage, validation and byte ranges."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from studio.contracts.runtime import ArtifactCandidate
from studio.core.config import LimitsSettings
from studio.api import fixtures
from studio.storage import objects as objects_module
from studio.storage.objects import ObjectStore, StorageError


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


@pytest.fixture
def store(tmp_path: Path) -> ObjectStore:
    limits = LimitsSettings(
        max_artifacts=4,
        max_job_bytes=1024,
        store_bytes=10 * 1024,
        reserve_bytes=1024,
    )
    instance = ObjectStore(tmp_path, limits)
    instance.ensure_layout()
    return instance


def _stage(store: ObjectStore, fence: str = "fence-0001") -> Path:
    staging = store.new_staging(fence)
    (staging / "out.png").write_bytes(fixtures.png_checkerboard())
    return staging


def _stored_files(store: ObjectStore) -> list[Path]:
    return [path for path in store.objects_dir.rglob("*") if path.is_file()]


def test_new_staging_is_private_and_exclusive(store: ObjectStore) -> None:
    staging = store.new_staging("fence-a")
    assert staging.is_dir()
    assert (staging.stat().st_mode & 0o777) == 0o700
    with pytest.raises(FileExistsError):
        store.new_staging("fence-a")
    with pytest.raises(StorageError):
        store.new_staging("../escape")


def test_collect_places_hashed_file(store: ObjectStore) -> None:
    staging = _stage(store)
    payload = fixtures.png_checkerboard()
    collected = store.collect([_candidate("out.png")], staging)
    assert len(collected) == 1
    item = collected[0]
    assert item.bytes == len(payload)
    assert item.sha256 == hashlib.sha256(payload).hexdigest()
    assert item.path.read_bytes() == payload
    assert item.path.parent.name == item.key[:2]
    assert store.object_path(item.key) == item.path
    store.discard(collected)
    assert not item.path.exists()


def test_rejects_symlink(store: ObjectStore) -> None:
    staging = store.new_staging("fence-link")
    outside = staging.parent / "outside.bin"
    outside.write_bytes(b"secret")
    (staging / "link.png").symlink_to(outside)
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("link.png")], staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"
    assert _stored_files(store) == []


def test_rejects_hardlink(store: ObjectStore) -> None:
    staging = _stage(store, "fence-hard")
    os.link(staging / "out.png", staging / "hard.png")
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("hard.png")], staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"


def test_rejects_traversal_and_absolute_paths(store: ObjectStore) -> None:
    staging = _stage(store, "fence-paths")
    for relative in ("../out.png", "/etc/passwd", "a/../../out.png", "a\\b.png", ""):
        with pytest.raises(StorageError):
            store.collect([_candidate(relative)], staging)


def test_rejects_directory_and_empty_file(store: ObjectStore) -> None:
    staging = _stage(store, "fence-dir")
    (staging / "nested").mkdir()
    (staging / "empty.png").write_bytes(b"")
    with pytest.raises(StorageError):
        store.collect([_candidate("nested")], staging)
    with pytest.raises(StorageError):
        store.collect([_candidate("empty.png")], staging)


def test_rejects_too_many_artifacts(store: ObjectStore) -> None:
    staging = store.new_staging("fence-many")
    candidates = []
    for index in range(5):
        name = f"out{index}.png"
        (staging / name).write_bytes(b"x")
        candidates.append(_candidate(name))
    with pytest.raises(StorageError) as excinfo:
        store.collect(candidates, staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"


def test_rejects_oversized_job(store: ObjectStore) -> None:
    staging = store.new_staging("fence-big")
    (staging / "big.png").write_bytes(b"x" * 2048)
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("big.png")], staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"


def test_disk_full_probe_blocks_placement(store: ObjectStore, monkeypatch) -> None:
    staging = _stage(store, "fence-full")
    monkeypatch.setattr(objects_module, "free_bytes", lambda _path: 0)
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("out.png")], staging)
    assert excinfo.value.code == "DISK_FULL"
    assert _stored_files(store) == []


def test_failure_before_rename_leaves_no_object(store: ObjectStore, monkeypatch) -> None:
    staging = _stage(store, "fence-rename")

    def broken_replace(*args, **kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(objects_module.os, "replace", broken_replace)
    with pytest.raises(StorageError):
        store.collect([_candidate("out.png")], staging)
    assert _stored_files(store) == []


def test_fsync_failure_leaves_no_object(store: ObjectStore, monkeypatch) -> None:
    staging = _stage(store, "fence-fsync")
    calls = {"count": 0}
    real_fsync = os.fsync

    def failing_fsync(descriptor):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError(5, "fsync failed")
        return real_fsync(descriptor)

    monkeypatch.setattr(objects_module.os, "fsync", failing_fsync)
    with pytest.raises(StorageError):
        store.collect([_candidate("out.png")], staging)
    assert _stored_files(store) == []


def test_discard_after_rename(store: ObjectStore) -> None:
    staging = _stage(store, "fence-discard")
    collected = store.collect([_candidate("out.png")], staging)
    store.discard(collected)
    assert not collected[0].path.exists()
    assert _stored_files(store) == []


def test_put_bytes_and_capacity(store: ObjectStore, monkeypatch) -> None:
    stored = store.put_bytes(b"hello")
    assert stored.path.read_bytes() == b"hello"
    assert stored.sha256 == hashlib.sha256(b"hello").hexdigest()
    store.discard([stored])
    monkeypatch.setattr(objects_module, "free_bytes", lambda _path: 0)
    with pytest.raises(StorageError) as excinfo:
        store.put_bytes(b"hello")
    assert excinfo.value.code == "DISK_FULL"


def test_recover_orphans_quarantines_unknown(store: ObjectStore) -> None:
    known = store.put_bytes(b"known")
    unknown = store.put_bytes(b"unknown")
    result = store.recover_orphans({known.key})
    assert result["quarantined"] == 1
    assert known.path.exists()
    assert not unknown.path.exists()
    assert (store.quarantine_dir / unknown.key).exists()


def test_staging_cleanup(store: ObjectStore) -> None:
    store.new_staging("fence-one")
    store.new_staging("fence-two")
    assert store.cleanup_all_staging() == 2
    assert list(store.staging_dir.iterdir()) == []


def test_read_range_semantics(tmp_path: Path) -> None:
    path = tmp_path / "blob.bin"
    path.write_bytes(b"0123456789")
    full = ObjectStore.read_range(path, None)
    assert (full.status, full.start, full.end, full.total) == (200, 0, 9, 10)
    partial = ObjectStore.read_range(path, "bytes=2-4")
    assert (partial.status, partial.start, partial.end) == (206, 2, 4)
    assert path.read_bytes()[partial.start : partial.end + 1] == b"234"
    suffix = ObjectStore.read_range(path, "bytes=-3")
    assert (suffix.status, suffix.start, suffix.end) == (206, 7, 9)
    open_ended = ObjectStore.read_range(path, "bytes=5-")
    assert (open_ended.status, open_ended.start, open_ended.end) == (206, 5, 9)
    for header in ("bytes=999-", "bytes=5-2", "bytes=0-1,3-4", "items=0-1", "bytes="):
        invalid = ObjectStore.read_range(path, header)
        assert invalid.status == 416
        assert invalid.total == 10
