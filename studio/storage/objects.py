"""Private binary object storage.

Layout under the data directory::

    objects/<key[:2]>/<key>   published content, one file per asset
    staging/<fence>/          per-job scratch directory owned by the runtime
    quarantine/<name>         unregistered objects found during recovery

Every published file is copied through a Core-owned temporary file, hashed while
copying, fsynced and atomically renamed.  Runtime output is never trusted:
symlinks, hardlinks, absolute paths and ``..`` escapes are rejected before a
single byte reaches the store.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence

from studio.contracts.runtime import ArtifactCandidate
from studio.core.config import LimitsSettings

CHUNK_BYTES = 1024 * 1024
TEMP_PREFIX = ".tmp-"
FENCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

STORAGE_CODES = frozenset(
    {"ARTIFACT_INVALID", "DISK_FULL", "CLEANUP_UNVERIFIED", "INTERNAL"}
)


class StorageError(Exception):
    """A storage failure with a public, sanitised error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message


@dataclass(frozen=True)
class StoredObject:
    key: str
    path: Path
    bytes: int
    sha256: str


@dataclass(frozen=True)
class CollectedArtifact:
    key: str
    relative_path: str
    path: Path
    bytes: int
    sha256: str
    format: str
    media_type: str
    role: str
    preview_kind: str | None
    parents: tuple[str, ...]
    metadata: Mapping[str, object]


@dataclass(frozen=True)
class RangeResult:
    status: int
    start: int
    end: int
    total: int

    @property
    def length(self) -> int:
        if self.status == 416:
            return 0
        return self.end - self.start + 1


def free_bytes(path: Path) -> int:
    """Free bytes on the filesystem holding ``path`` (monkeypatched in tests)."""
    return int(shutil.disk_usage(path).free)


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class ObjectStore:
    def __init__(
        self,
        root: Path,
        limits: LimitsSettings,
    ) -> None:
        self.root = Path(root)
        self.limits = limits
        self.objects_dir = self.root / "objects"
        self.staging_dir = self.root / "staging"
        self.quarantine_dir = self.root / "quarantine"

    # -- layout ---------------------------------------------------------
    def ensure_layout(self) -> None:
        for directory in (
            self.root,
            self.objects_dir,
            self.staging_dir,
            self.quarantine_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def object_path(self, key: str) -> Path:
        if not re.fullmatch(r"[0-9a-f-]{36}", key):
            raise StorageError("INTERNAL", "The object key is not valid")
        return self.objects_dir / key[:2] / key

    def new_staging(self, fence: str) -> Path:
        if not FENCE_PATTERN.match(fence) or fence in (".", ".."):
            raise StorageError("INTERNAL", "The staging fence is not valid")
        self.staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.staging_dir / fence
        path.mkdir(mode=0o700, exist_ok=False)
        return path

    def staging_path(self, fence: str) -> Path:
        return self.staging_dir / fence

    # -- capacity -------------------------------------------------------
    def usage(self) -> int:
        total = 0
        if not self.objects_dir.exists():
            return 0
        for directory, _, files in os.walk(self.objects_dir):
            for name in files:
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    continue
        return total

    def _check_capacity(self, additional: int) -> None:
        if additional <= 0:
            return
        budget = self.limits.store_bytes - self.limits.reserve_bytes
        if self.usage() + additional > budget:
            raise StorageError("DISK_FULL", "The configured storage is full")
        if free_bytes(self.root) < additional + self.limits.reserve_bytes:
            raise StorageError("DISK_FULL", "The data filesystem is full")

    # -- staging cleanup ------------------------------------------------
    def cleanup_staging(self, fence: str) -> None:
        if not FENCE_PATTERN.match(fence):
            return
        shutil.rmtree(self.staging_dir / fence, ignore_errors=True)

    def cleanup_all_staging(self) -> int:
        if not self.staging_dir.exists():
            return 0
        removed = 0
        for entry in self.staging_dir.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        return removed

    # -- validation -----------------------------------------------------
    @staticmethod
    def _validate_relative(staging: Path, relative: str) -> tuple[Path, os.stat_result]:
        if not relative or "\x00" in relative or "\\" in relative:
            raise StorageError("ARTIFACT_INVALID", "An artifact path is not valid")
        pure = PurePosixPath(relative)
        if pure.is_absolute() or any(part in ("..", "") for part in pure.parts):
            raise StorageError("ARTIFACT_INVALID", "An artifact path is not valid")
        candidate = staging / relative
        try:
            info = os.lstat(candidate)
        except OSError:
            raise StorageError("ARTIFACT_INVALID", "An artifact is missing") from None
        if not stat.S_ISREG(info.st_mode):
            raise StorageError("ARTIFACT_INVALID", "An artifact is not a regular file")
        if info.st_nlink != 1:
            raise StorageError("ARTIFACT_INVALID", "A linked artifact was rejected")
        if info.st_size <= 0:
            raise StorageError("ARTIFACT_INVALID", "An artifact is empty")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            raise StorageError("ARTIFACT_INVALID", "An artifact is missing") from None
        staging_root = staging.resolve()
        if resolved != staging_root and staging_root not in resolved.parents:
            raise StorageError("ARTIFACT_INVALID", "An artifact escapes the staging area")
        return candidate, info

    # -- placement ------------------------------------------------------
    def _place_file(self, source: Path, expected_bytes: int) -> StoredObject:
        key = str(uuid.uuid4())
        target = self.object_path(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = target.parent / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
        digest = hashlib.sha256()
        written = 0
        try:
            descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as reader, open(temp, "xb") as writer:
                while chunk := reader.read(CHUNK_BYTES):
                    written += len(chunk)
                    if written > expected_bytes:
                        raise StorageError(
                            "ARTIFACT_INVALID", "An artifact changed while being copied"
                        )
                    digest.update(chunk)
                    writer.write(chunk)
                writer.flush()
                os.fsync(writer.fileno())
            if written != expected_bytes:
                raise StorageError("ARTIFACT_INVALID", "An artifact changed while being copied")
            os.replace(temp, target)
            _fsync_dir(target.parent)
        except StorageError:
            _unlink(temp)
            _rmdir_if_empty(target.parent)
            raise
        except OSError as exc:
            _unlink(temp)
            _rmdir_if_empty(target.parent)
            if exc.errno in (28, 122):  # ENOSPC / EDQUOT
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise StorageError("ARTIFACT_INVALID", "An artifact could not be stored") from None
        return StoredObject(key=key, path=target, bytes=written, sha256=digest.hexdigest())

    def put_bytes(self, data: bytes) -> StoredObject:
        """Store already-validated bytes (used by asset import)."""
        if not data:
            raise StorageError("ARTIFACT_INVALID", "The uploaded file is empty")
        self._check_capacity(len(data))
        temp_dir = self.objects_dir / "incoming"
        temp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = temp_dir / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
        digest = hashlib.sha256(data)
        key = str(uuid.uuid4())
        target = self.object_path(key)
        try:
            with open(temp, "xb") as writer:
                writer.write(data)
                writer.flush()
                os.fsync(writer.fileno())
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.replace(temp, target)
            _fsync_dir(target.parent)
        except OSError as exc:
            _unlink(temp)
            _rmdir_if_empty(target.parent)
            if exc.errno in (28, 122):
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise StorageError("INTERNAL", "The file could not be stored") from None
        return StoredObject(key=key, path=target, bytes=len(data), sha256=digest.hexdigest())

    def collect(
        self,
        candidates: Sequence[ArtifactCandidate],
        staging: Path,
        *,
        job_id: str | None = None,
    ) -> list[CollectedArtifact]:
        if not candidates:
            raise StorageError("ARTIFACT_INVALID", "The runtime produced no artifacts")
        if len(candidates) > self.limits.max_artifacts:
            raise StorageError("ARTIFACT_INVALID", "Too many artifacts were produced")
        seen: set[str] = set()
        validated: list[tuple[ArtifactCandidate, Path, int]] = []
        total = 0
        for candidate in candidates:
            relative = str(candidate.relative_path)
            if relative in seen:
                raise StorageError("ARTIFACT_INVALID", "An artifact path was reused")
            seen.add(relative)
            path, info = self._validate_relative(staging, relative)
            total += int(info.st_size)
            if total > self.limits.max_job_bytes:
                raise StorageError("ARTIFACT_INVALID", "The job output is too large")
            validated.append((candidate, path, int(info.st_size)))
        self._check_capacity(total)
        collected: list[CollectedArtifact] = []
        try:
            for candidate, path, size in validated:
                stored = self._place_file(path, size)
                collected.append(
                    CollectedArtifact(
                        key=stored.key,
                        relative_path=str(candidate.relative_path),
                        path=stored.path,
                        bytes=stored.bytes,
                        sha256=stored.sha256,
                        format=str(candidate.format),
                        media_type=str(candidate.media_type),
                        role=str(candidate.role),
                        preview_kind=candidate.preview_kind,
                        parents=tuple(str(parent) for parent in candidate.parent_paths),
                        metadata=dict(candidate.metadata),
                    )
                )
        except BaseException:
            self.discard(collected)
            raise
        return collected

    def discard(self, collected: Sequence[CollectedArtifact | StoredObject]) -> None:
        parents: set[Path] = set()
        for item in collected:
            _unlink(item.path)
            parents.add(item.path.parent)
        for directory in parents:
            try:
                directory.rmdir()
            except OSError:
                continue

    # -- recovery -------------------------------------------------------
    def recover_orphans(self, known_keys: Iterable[str]) -> dict[str, int]:
        known = set(known_keys)
        self.quarantine_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        scanned = kept = quarantined = 0
        if not self.objects_dir.exists():
            return {"scanned": 0, "kept": 0, "quarantined": 0}
        for directory, _, files in os.walk(self.objects_dir):
            for name in files:
                scanned += 1
                if not name.startswith(TEMP_PREFIX) and name in known:
                    kept += 1
                    continue
                source = Path(directory) / name
                target = self.quarantine_dir / name
                if target.exists():
                    target = self.quarantine_dir / f"{name}.{uuid.uuid4().hex[:8]}"
                try:
                    os.replace(source, target)
                    quarantined += 1
                except OSError:
                    continue
        return {"scanned": scanned, "kept": kept, "quarantined": quarantined}

    # -- delivery -------------------------------------------------------
    @staticmethod
    def read_range(path: Path, range_header: str | None) -> RangeResult:
        try:
            total = os.stat(path).st_size
        except OSError:
            raise StorageError("INTERNAL", "The object is unavailable") from None
        if total <= 0:
            raise StorageError("INTERNAL", "The object is empty")
        if range_header is None or not range_header.strip():
            return RangeResult(status=200, start=0, end=total - 1, total=total)
        header = range_header.strip()
        if not header.lower().startswith("bytes="):
            return RangeResult(status=416, start=0, end=-1, total=total)
        spec = header[len("bytes=") :].strip()
        if not spec or "," in spec:
            return RangeResult(status=416, start=0, end=-1, total=total)
        start_text, _, end_text = spec.partition("-")
        try:
            if start_text == "":
                suffix = int(end_text)
                if suffix <= 0:
                    return RangeResult(status=416, start=0, end=-1, total=total)
                start = max(0, total - suffix)
                end = total - 1
            else:
                start = int(start_text)
                end = int(end_text) if end_text else total - 1
        except ValueError:
            return RangeResult(status=416, start=0, end=-1, total=total)
        if start < 0 or start >= total or end < start:
            return RangeResult(status=416, start=0, end=-1, total=total)
        return RangeResult(status=206, start=start, end=min(end, total - 1), total=total)


def _unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        return


def _rmdir_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        return
