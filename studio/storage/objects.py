"""Private binary object storage.

Layout under the data directory::

    objects/<key[:2]>/<key>   published content, one file per asset
    objects/.pending/<key>    deletion markers retried after a restart
    objects/incoming/         bounded upload staging (never public)
    staging/<fence>/          per-job scratch directory owned by the runtime
    .native/<fence>/          Core-owned framed native output (never public)
    quarantine/<name>         unregistered objects found during recovery

Every published file is copied through a Core-owned temporary file, validated
from that private copy, hashed while copying, fsynced and atomically renamed.
Runtime output is never trusted: symlinks, hardlinks, absolute paths and ``..``
escapes are rejected before a single byte reaches the store.  Collection walks
the staging tree with directory file descriptors so a path swap cannot redirect
the copy to another file.

A native child spawned through the staging gate never writes into
``staging/<fence>``: that tree is made read-only and the child sends framed
artifacts on a Core-owned descriptor (see :mod:`studio.storage.staging`).  Core
checks the aggregate frame size against the reserved fence quota before reading
a payload and moves accepted files into staging only after the leader and every
member of its process group/session are gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import fcntl
import functools
import hashlib
import json
import os
import re
import select
import shutil
import signal
import sys
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from studio.contracts.runtime import ArtifactCandidate, RuntimeFault
from studio.core import media
from studio.core.config import LimitsSettings
from studio.storage.staging import (
    NATIVE_OUTPUT_FD_ENV,
    NATIVE_OUTPUT_HEADER_MAX,
    NATIVE_OUTPUT_PROTOCOL_ENV,
    NATIVE_OUTPUT_PROTOCOL_VERSION,
    register_staging_limit,
    staging_limit,
    unregister_staging_limit,
    unregister_staging_tree,
)

CHUNK_BYTES = 1024 * 1024
TEMP_PREFIX = ".tmp-"
FENCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RETIRED_NATIVE_PREFIX = ".retired-"
NEW_NATIVE_PREFIX = ".new-"
NATIVE_ACTIVE = ".active"
NATIVE_REAPED = ".reaped"
NATIVE_PREPARED = ".prepared"
NATIVE_PERMITTED = ".permitted"
KEY_PATTERN = re.compile(r"^[0-9a-f-]{36}$")
PENDING_DIR = ".pending"
INCOMING_DIR = "incoming"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

#: Adapter output is written under a ``.tmp-`` name inside the staging fence and
#: renamed into place under the ledger lock.  ``usage()`` skips those temp names
#: in staging, so the reservation, not the partially written file, is what the
#: budget sees while the adapter is still writing.

#: Chunked uploads grow their reservation in steps of this size so a single
#: request does not re-walk the store for every frame.  A step is only taken
#: when it fits; otherwise exactly the frame size is reserved.
UPLOAD_RESERVE_STEP = 1024 * 1024

#: Quarantine is bounded so a stream of corrupt or orphaned files cannot fill
#: the store.  Oldest entries are reclaimed first.
QUARANTINE_MAX_BYTES = 1024 * 1024 * 1024
QUARANTINE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60

#: Uploads stream to disk through this many concurrent slots.  The limit is a
#: memory/IO budget, not a per-principal quota.
UPLOAD_CONCURRENCY = 4

#: How often the native worker monitor re-walks the staging tree.  Framed
#: output goes to Core's private area, so any growth here is a direct write
#: that bypassed the read-only boundary; the monitor is a defence in depth.
NATIVE_MONITOR_INTERVAL = 0.02

#: How long an aborted native worker group gets to die after ``SIGKILL`` before
#: the boundary stops waiting for it.  The whole group is already signalled.
NATIVE_REAP_TIMEOUT = 10.0

DISK_FULL_ERRNOS = (errno.ENOSPC, errno.EDQUOT)

STORAGE_CODES = frozenset(
    {"ARTIFACT_INVALID", "DISK_FULL", "CLEANUP_UNVERIFIED", "INTERNAL"}
)


class StorageError(Exception):
    """A storage failure with a public, sanitised error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message


class _Reservation:
    """A byte reservation against the shared store budget.

    ``amount`` is the number of bytes a writer owns that
    :meth:`ObjectStore.usage` does not count yet: placement temps, private
    input copies and (while a body is streaming) upload intake.  A byte stays
    reserved for its whole life under a temporary name and is only settled
    after the rename to its final name succeeded, so ``usage() +
    reserved_bytes`` counts every byte exactly once even while another writer
    walks the store.  A reservation is released on success, error, discard,
    disconnect and staging cleanup.
    """

    __slots__ = ("_store", "_amount", "_released")

    def __init__(self, store: ObjectStore) -> None:
        self._store = store
        self._amount = 0
        self._released = False

    @property
    def amount(self) -> int:
        return self._amount

    def ensure(self, size: int, *, step: int = 0) -> None:
        """Reserve at least ``size`` bytes that are not on disk yet."""
        size = int(size)
        if size <= self._amount:
            return
        extra = size - self._amount
        # Cheap, lock-free probe: a write that cannot possibly fit fails before
        # taking the ledger lock (and before any bytes are touched).
        self._store._check_capacity(extra)
        if step and extra < step and self._store._extend(self, step, probe=True):
            return
        self._store._extend(self, extra)

    def materialise(self, size: int) -> None:
        """Move ``size`` reserved bytes to the on-disk side of the ledger.

        Only used by upload intake, whose file keeps one stable name for its
        whole life: the walk always sees it, so counting it in ``usage()`` and
        dropping the reservation cannot hide the bytes.
        """
        if int(size) <= 0:
            return
        self._store._materialise(self, int(size))

    def settle(self, size: int) -> None:
        """The ``size`` bytes are now visible under their final name."""
        if int(size) <= 0:
            return
        self._store._settle(self, int(size))

    def release(self) -> None:
        self._store._release(self)

    def __enter__(self) -> _Reservation:
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.release()
        return False


class _PendingWrite:
    """One adapter output that holds a reservation until it is renamed.

    The bytes live under a ``.tmp-`` name inside the staging fence while the
    adapter writes them.  :meth:`ObjectStore.usage` skips staging temp names, so
    the ledger sees exactly one charge for the output at every instant: the
    reservation while the file is still private, then the settled staging file
    once the rename is complete.
    """

    __slots__ = ("_gate", "path", "_reservation", "_size", "_committed", "_aborted")

    def __init__(
        self,
        gate: _StoreStagingGate,
        path: Path,
        reservation: _Reservation,
        size: int,
    ) -> None:
        self._gate = gate
        self.path = path
        self._reservation = reservation
        self._size = int(size)
        self._committed = False
        self._aborted = False

    def commit(self, target: Path) -> None:
        """Settle the reservation and rename the private file into place."""
        if self._committed or self._aborted:
            raise StorageError("INTERNAL", "A staged write was already finished")
        store = self._gate.store
        store._require_ownership()
        try:
            written = int(os.lstat(self.path).st_size)
        except OSError:
            raise StorageError("ARTIFACT_INVALID", "An artifact could not be stored") from None
        if written > self._size:
            raise StorageError("ARTIFACT_INVALID", "A write exceeded its staging budget")
        store._settle_rename(self._reservation, written, self.path, Path(target))
        self._committed = True
        # A short write leaves part of the reservation unused; return it.
        self._reservation.release()

    def abort(self) -> None:
        if self._committed or self._aborted:
            return
        self._aborted = True
        _unlink(self.path)
        self._reservation.release()


async def _spawn_limited(
    argv: Sequence[str],
    quota: int,
    options: Mapping[str, object],
    *,
    env: Mapping[str, str],
    pass_fds: Sequence[int],
    control: int,
    lease: Path,
) -> asyncio.subprocess.Process:
    """Launch the supervisor, which owns the worker tree and its resource limits."""
    kwargs = dict(options)
    if "preexec_fn" in kwargs:
        raise ValueError("spawn_worker owns the child's resource limits")
    inherited = tuple(dict.fromkeys((*kwargs.pop("pass_fds", ()), *pass_fds)))
    kwargs.update(
        start_new_session=True, env=dict(env), pass_fds=(*inherited, control), close_fds=True
    )
    supervisor = Path(__file__).resolve().parents[1] / "runtime" / "native_supervisor.py"
    return await asyncio.create_subprocess_exec(
        sys.executable, "-I", supervisor, str(control), str(lease), str(quota),
        str(len(inherited)), *map(str, inherited), *argv, **kwargs,
    )


class _ProtocolError(Exception):
    """A native worker sent bytes that do not match the framed protocol."""


class _Aborted(Exception):
    """The output reader was told to stop (cancellation or cleanup)."""


def _force_rmtree(path: Path) -> None:
    """Make the directories writable through no-follow descriptors, then remove them."""
    try:
        fd = _open_cleanup_dir(path)
    except FileNotFoundError:
        return
    except NotADirectoryError:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        return
    try:
        _make_dirs_writable(fd)
    finally:
        os.close(fd)
    # Python's POSIX fd-based rmtree checks for directory swaps and unlinks
    # symlinks and regular files without touching their targets or inodes.
    shutil.rmtree(path)


def _make_dirs_writable(fd: int) -> None:
    os.fchmod(fd, 0o700)
    for name in os.listdir(fd):
        try:
            child = _open_cleanup_dir(name, parent=fd)
        except (FileNotFoundError, NotADirectoryError):
            continue
        try:
            _make_dirs_writable(child)
        finally:
            os.close(child)


def _open_cleanup_dir(path: Path | str, *, parent: int | None = None) -> int:
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(path, os.O_RDONLY | flags, dir_fd=parent)
    except PermissionError:
        if not hasattr(os, "O_PATH"):
            raise
        # O_PATH pins even a mode-000 directory. The proc link refers to the
        # verified descriptor, never to a link supplied in staging.
        fd = os.open(path, os.O_PATH | flags, dir_fd=parent)
        try:
            pinned = f"/proc/self/fd/{fd}"
            os.chmod(pinned, 0o700)
            return os.open(pinned, os.O_RDONLY | os.O_DIRECTORY)
        finally:
            os.close(fd)


@contextmanager
def _open_tree_path(root: Path, parts: tuple[str, ...]) -> Iterator[int]:
    """Open a staging entry without following any link in the path."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for index, name in enumerate(parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if index < len(parts) - 1:
                flags |= os.O_DIRECTORY
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory_path(
    base: Path, parts: tuple[str, ...], *, create_children: bool = False
) -> Iterator[tuple[int, list[tuple[int, int]]]]:
    """Walk without following links, retaining only the final directory FD."""
    current = os.open(base, DIRECTORY_FLAGS)
    identities = []
    try:
        for index, part in enumerate(parts):
            info = os.fstat(current)
            identities.append((info.st_dev, info.st_ino))
            try:
                following = os.open(part, DIRECTORY_FLAGS, dir_fd=current)
            except FileNotFoundError:
                if not create_children or index == 0:
                    raise
                _verify_directory_path(base, parts[:index], identities)
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=current)
                following = os.open(part, DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = following
        info = os.fstat(current)
        identities.append((info.st_dev, info.st_ino))
        yield current, identities
    finally:
        os.close(current)


def _verify_directory_path(base: Path, parts: tuple[str, ...], expected: list[tuple[int, int]]) -> None:
    with _directory_path(base, parts) as (_, actual):
        if actual != expected:
            raise StorageError("ARTIFACT_INVALID", "The worker output directory changed")


def _native_entry_matches(parent: int, name: str, expected: os.stat_result) -> bool:
    return os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), expected)


@functools.cache
def _renameat2():
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "Atomic native placement is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename


def _rename_native_noreplace(source: int, destination: int, name: str) -> None:
    """Move within the Linux store, with the kernel checking destination absence."""
    _rename_noreplace(source, name, destination, name)


def _rename_noreplace(source: int, old_name: str, destination: int, new_name: str) -> None:
    rename_noreplace = 1  # Linux RENAME_NOREPLACE
    if _renameat2()(
        source, os.fsencode(old_name), destination, os.fsencode(new_name), rename_noreplace
    ) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


class _NativeDestinationOccupied(StorageError):
    """A separate entry occupies an otherwise verified staging destination."""


@contextmanager
def _place_native_file(
    source: int, destination: int, name: str, verify: Callable[[], None]
) -> Iterator[os.stat_result]:
    """Keep a placed inode pinned until the enclosing batch succeeds."""
    original_fd = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=source
    )
    try:
        original = os.fstat(original_fd)
        if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
            raise StorageError("ARTIFACT_INVALID", "The worker output file changed")
        verify()
        try:
            try:
                _rename_native_noreplace(source, destination, name)
            except FileExistsError:
                verify()
                raise _NativeDestinationOccupied(
                    "ARTIFACT_INVALID", "The worker output path was reused"
                ) from None
            os.fsync(destination)
            verify()
            yield original
        except BaseException:
            # The visible path may now name a different directory or inode.
            with contextlib.suppress(FileNotFoundError):
                if _native_entry_matches(destination, name, original):
                    os.unlink(name, dir_fd=destination)
            raise
    finally:
        os.close(original_fd)


def _make_tree_readonly(root: Path) -> list[tuple[tuple[str, ...], os.stat_result]]:
    saved = []
    try:
        for directory, _dirs, files in os.walk(root, followlinks=False):
            parts = Path(directory).relative_to(root).parts
            for entry in (parts, *(parts + (name,) for name in files)):
                try:
                    with _open_tree_path(root, entry) as fd:
                        info = os.fstat(fd)
                        if stat.S_ISDIR(info.st_mode) or (
                            stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        ):
                            saved.append((entry, info))
                            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o222)
                except OSError:
                    continue
    except BaseException:
        _restore_tree_modes(root, saved)
        raise
    return saved


def _restore_tree_modes(
    root: Path, saved: Sequence[tuple[tuple[str, ...], os.stat_result]]
) -> None:
    for parts, original in reversed(saved):
        try:
            with _open_tree_path(root, parts) as fd:
                info = os.fstat(fd)
                if os.path.samestat(info, original) and (
                    stat.S_ISDIR(info.st_mode) or info.st_nlink == 1
                ):
                    os.fchmod(fd, stat.S_IMODE(original.st_mode))
        except OSError:
            continue


def _await_native_reap(lease: Path) -> None:
    deadline = time.monotonic() + NATIVE_REAP_TIMEOUT
    while True:
        try:
            fd = os.open(lease / ".reaped", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            pass
        else:
            try:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
        if time.monotonic() >= deadline:
            raise StorageError("CLEANUP_UNVERIFIED", "The native worker could not be recovered")
        time.sleep(0.01)


class _NativeProcess:
    """A native worker started through the staging gate (U02).

    Behaves like the ``asyncio.subprocess.Process`` it wraps (``pid``,
    ``returncode``, ``wait``, ``communicate``; every other attribute is
    forwarded) but settles the staging reservation before it reports the exit.
    The child cannot write into ``plan.staging``: its framed output arrives on
    a Core-owned descriptor, is checked against the fence quota, and is moved
    into the staging tree only after the leader and every process-group member
    are gone.  A worker that hit its quota, bypassed the protocol or tried to
    write into the read-only tree is removed and reported as
    ``RuntimeFault("DISK_FULL", ...)``.
    """

    __slots__ = (
        "_store",
        "_fence",
        "_root",
        "_reservation",
        "_quota",
        "_baseline",
        "_process",
        "_monitor",
        "_monitor_scan",
        "_monitor_state_lock",
        "_monitor_active_scans",
        "_monitor_scans_idle",
        "_monitor_closed",
        "_reader",
        "_read_fd",
        "_control_fd",
        "_control_lock",
        "_settle_lock",
        "_output_dir",
        "_accepted",
        "_accepted_paths",
        "_accepted_total",
        "_stop_reader",
        "_reader_failure",
        "_quiesced",
        "_prepared_cleanup",
        "_discard_staging",
        "_settled",
        "_failure",
        "_killed",
    )

    def __init__(
        self,
        store: ObjectStore,
        fence: str,
        root: Path,
        reservation: _Reservation,
        quota: int,
        baseline: int,
        process: asyncio.subprocess.Process,
        read_fd: int,
        control_fd: int,
        output_dir: Path,
    ) -> None:
        self._process = process
        self._store = store
        self._fence = fence
        self._root = Path(root)
        self._reservation = reservation
        self._quota = int(quota)
        self._baseline = int(baseline)
        self._monitor: asyncio.Task[None] | None = None
        self._monitor_scan: asyncio.Future[int] | None = None
        self._monitor_state_lock = threading.Lock()
        self._monitor_active_scans = 0
        self._monitor_scans_idle = threading.Event()
        self._monitor_scans_idle.set()
        self._monitor_closed = False
        self._reader = threading.Thread(target=self._read_output, name="native-output")
        self._settle_lock = threading.Lock()
        self._control_fd: int | None = control_fd
        self._control_lock = threading.Lock()
        self._read_fd: int | None = int(read_fd)
        self._output_dir = Path(output_dir)
        self._accepted: list[tuple[str, Path, int]] = []
        self._accepted_paths: set[str] = set()
        self._accepted_total = 0
        self._stop_reader = threading.Event()
        self._reader_failure: RuntimeFault | None = None
        self._quiesced = False
        self._prepared_cleanup = False
        self._discard_staging = False
        self._settled = False
        self._failure: RuntimeFault | None = None
        self._killed = False

    def __repr__(self) -> str:
        return f"<native worker pid={self._process.pid} quota={self._quota}>"

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    def __getattr__(self, name: str) -> object:
        return getattr(self._process, name)

    # -- framed output --------------------------------------------------
    def _read_exact(self, count: int, *, allow_eof: bool = False) -> bytes:
        """Read exactly ``count`` bytes from the child's output descriptor."""
        data = bytearray()
        while len(data) < count:
            if self._stop_reader.is_set():
                raise _Aborted()
            descriptor = self._read_fd
            if descriptor is None:
                raise _ProtocolError("the output descriptor was closed")
            try:
                ready, _, _ = select.select([descriptor], [], [], 0.05)
            except (OSError, ValueError):
                raise _Aborted() from None
            if not ready:
                continue
            try:
                chunk = os.read(descriptor, count - len(data))
            except InterruptedError:  # pragma: no cover - rare
                continue
            except OSError:
                raise _Aborted() from None
            if not chunk:
                if not data and allow_eof:
                    return b""
                raise _ProtocolError("the output frame was truncated")
            data += chunk
        return bytes(data)

    def _consume_frames(self) -> None:
        """Read framed artifacts until EOF; enforce the aggregate quota."""
        while True:
            raw_length = self._read_exact(4, allow_eof=True)
            if not raw_length:
                return
            header_length = int.from_bytes(raw_length, "big")
            if header_length <= 0 or header_length > NATIVE_OUTPUT_HEADER_MAX:
                raise _ProtocolError("the output frame header is not valid")
            try:
                header = json.loads(self._read_exact(header_length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise _ProtocolError("the output frame header is not valid") from None
            if not isinstance(header, dict):
                raise _ProtocolError("the output frame header is not valid")
            relative = header.get("path")
            size = header.get("size")
            if (
                not isinstance(relative, str)
                or len(relative) > 4096
                or not isinstance(size, int)
                or isinstance(size, bool)
                or size <= 0
            ):
                raise _ProtocolError("the output frame header is not valid")
            try:
                parts = self._store._parts(relative)
            except StorageError:
                raise _ProtocolError("the output path is not valid") from None
            if any(part.startswith(".") for part in parts):
                raise _ProtocolError("the output path is not valid")
            if parts[0] == "inputs" or parts[-1].startswith(TEMP_PREFIX):
                raise _ProtocolError("the output path is not valid")
            if relative in self._accepted_paths:
                raise _ProtocolError("the output path was reused")
            if self._accepted_total + size > self._quota:
                # Checked before a payload byte is read or written.
                raise StorageError("DISK_FULL", "The configured storage is full")
            target = self._output_dir.joinpath(*parts)
            try:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                descriptor = os.open(
                    target,
                    os.O_CREAT
                    | os.O_EXCL
                    | os.O_WRONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                )
            except OSError as exc:
                if exc.errno in (*DISK_FULL_ERRNOS, errno.EMFILE, errno.ENFILE):
                    raise
                raise _ProtocolError("the output path is not available") from None
            try:
                remaining = size
                while remaining:
                    chunk = self._read_exact(min(remaining, CHUNK_BYTES))
                    _write_all(descriptor, chunk)
                    remaining -= len(chunk)
                os.fsync(descriptor)
            except BaseException:
                os.close(descriptor)
                _unlink(target)
                raise
            else:
                os.close(descriptor)
            self._accepted.append((relative, target, size))
            self._accepted_paths.add(relative)
            self._accepted_total += size

    def _read_output(self) -> None:
        try:
            self._consume_frames()
        except _Aborted:
            return
        except StorageError as exc:
            self._reader_failure = RuntimeFault(exc.code, exc.public_message)
            self._killed = True
            self._kill_group()
        except _ProtocolError:
            self._reader_failure = RuntimeFault(
                "ARTIFACT_INVALID", "The worker output protocol is not valid"
            )
            self._killed = True
            self._kill_group()
        except OSError as exc:
            self._reader_failure = RuntimeFault(
                "DISK_FULL" if exc.errno in DISK_FULL_ERRNOS else "INTERNAL",
                "The configured storage is full"
                if exc.errno in DISK_FULL_ERRNOS
                else "The worker output could not be read",
            )
            self._killed = True
            self._kill_group()
        except BaseException:
            self._reader_failure = RuntimeFault(
                "INTERNAL", "The worker output could not be read"
            )
            self._killed = True
            self._kill_group()

    def _close_read_fd(self) -> None:
        descriptor = self._read_fd
        self._read_fd = None
        if descriptor is None:
            return
        try:
            os.close(descriptor)
        except OSError:
            pass

    def _monitor_owns_fence(self) -> bool:
        """Whether this worker still owns the fence its scan started for."""
        return (
            not self._monitor_closed
            and not self._settled
            and self._store._native_reservations.get(self._fence)
            is self._reservation
        )

    def _close_monitor(self) -> None:
        with self._monitor_state_lock:
            self._monitor_closed = True

    def _wait_monitor_idle(self) -> None:
        """Wait in a worker thread until every started monitor walk finished."""
        self._monitor_scans_idle.wait()

    def _begin_monitor_scan(self) -> bool:
        with self._monitor_state_lock:
            if self._monitor_closed:
                return False
            self._monitor_active_scans += 1
            self._monitor_scans_idle.clear()
            return True

    def _finish_monitor_scan(self) -> None:
        with self._monitor_state_lock:
            remaining = max(0, self._monitor_active_scans - 1)
            self._monitor_active_scans = remaining
            if remaining == 0:
                self._monitor_scans_idle.set()

    def _track_monitor_scan(self, scan: asyncio.Future[int]) -> asyncio.Future[int]:
        self._monitor_scan = scan

        def finished(future: asyncio.Future[int]) -> None:
            if not future.cancelled():
                try:
                    future.exception()
                except BaseException:
                    pass
            if self._monitor_scan is future:
                self._monitor_scan = None

        scan.add_done_callback(finished)
        return scan

    def _start_monitor_scan(self) -> asyncio.Future[int] | None:
        """Run one monitor walk in a tracked worker thread."""
        if not self._begin_monitor_scan():
            return None
        store = self._store

        def scan() -> int:
            try:
                return store._tree_bytes(self._root)
            finally:
                # Signal thread-based cleanup waiters directly from the worker,
                # independent of event-loop callback scheduling.
                self._finish_monitor_scan()

        tracker = getattr(store, "io_tracker", None)
        try:
            if tracker is not None:
                return tracker.start(self._fence, scan)
            loop = asyncio.get_running_loop()
            return loop.run_in_executor(None, scan)
        except BaseException:
            self._finish_monitor_scan()
            raise

    async def _wait_monitor_scan(self) -> None:
        """Wait for an in-flight monitor walk before destructive settlement."""
        scan = self._monitor_scan
        if scan is None:
            return
        try:
            await asyncio.shield(scan)
        except asyncio.CancelledError:
            raise
        except BaseException:
            pass
        finally:
            if scan.done() and self._monitor_scan is scan:
                self._monitor_scan = None

    async def _monitor_loop(self) -> None:
        """Kill the group if the child writes into the read-only tree."""
        while True:
            await asyncio.sleep(NATIVE_MONITOR_INTERVAL)
            if not self._monitor_owns_fence():
                # Cleanup or a restart released the fence: stop watching.
                return
            scan = self._start_monitor_scan()
            if scan is None:
                return
            self._track_monitor_scan(scan)
            try:
                total = await asyncio.shield(scan)
            except asyncio.CancelledError:
                raise
            except Exception:
                # An observation failure cannot prove a direct write; stop the
                # monitor rather than dying with an unhandled task exception.
                return
            # A slow walk can finish after cleanup released this reservation
            # (or a new worker reused the same fence name).  Re-check our own
            # reservation identity before acting on the stale result.
            if not self._monitor_owns_fence():
                return
            # The protocol writes only to Core's output area, never staging.
            # Any growth here is a direct write that bypassed the boundary.
            if total > self._baseline:
                self._killed = True
                self._kill_group()
                return

    def _kill_group(self) -> None:
        # EOF requests a stop without touching disk. Only the supervisor,
        # which owns the descendants, sends them signals.
        with self._control_lock:
            if self._control_fd is not None:
                _close_fd(self._control_fd)
                self._control_fd = None

    def kill(self) -> None:
        self._kill_group()

    def terminate(self) -> None:
        self._kill_group()

    def send_signal(self, signum: int) -> None:
        if signum not in (signal.SIGTERM, signal.SIGKILL):
            raise ValueError("Only worker stop signals are supported")
        self._kill_group()

    def _move_output(self) -> None:
        """Move accepted files into staging after the group is gone."""
        staging = self._store.staging_dir
        placed = []
        directories = {}
        try:
            with contextlib.ExitStack() as batch:
                for relative, _source, _size in self._accepted:
                    parts = self._store._parts(relative)
                    parents = (self._fence, *parts[:-1])
                    if parents not in directories:
                        target, identities = batch.enter_context(
                            _directory_path(staging, parents, create_children=True)
                        )
                        source, _ = batch.enter_context(
                            _directory_path(self._output_dir, parts[:-1])
                        )
                        verify = functools.partial(
                            _verify_directory_path, staging, parents, identities
                        )
                        directories[parents] = (source, target, verify)
                    source, target, verify = directories[parents]
                    original = batch.enter_context(
                        _place_native_file(source, target, parts[-1], verify)
                    )
                    placed.append((target, parts[-1], original))
                for _, _, verify in directories.values():
                    verify()
                for target, name, original in placed:
                    if not _native_entry_matches(target, name, original):
                        raise StorageError("ARTIFACT_INVALID", "The worker output file changed")
        except OSError as exc:
            if exc.errno in DISK_FULL_ERRNOS:
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            if exc.errno in (errno.EMFILE, errno.ENFILE, errno.ENOSYS, errno.EOPNOTSUPP):
                raise StorageError("INTERNAL", "Native placement is unavailable") from None
            raise StorageError(
                "ARTIFACT_INVALID", "The worker output could not be stored"
            ) from None

    def _settle_sync(self, *, abort: bool, remove_staging: bool = True) -> RuntimeFault | None:
        """Settle only after the supervisor and the actual reader prove quiescence."""
        with self._settle_lock:
            if self._settled:
                return self._failure
            # Align direct synchronous cleanup with the tracked async path:
            # stop new monitor walks, notify the supervisor to stop/reap the
            # worker before waiting for any real monitor walk worker, and keep
            # staging/reservation/flock until both the worker and I/O settle.
            self._close_monitor()
            if abort:
                self._stop_reader.set()
                self._kill_group()
            self._wait_monitor_idle()
            if not self._quiesced:
                try:
                    _await_native_reap(self._output_dir)
                except StorageError as exc:
                    self._stop_reader.set()
                    if self._reader.ident is not None:
                        self._reader.join()
                    self._close_read_fd()
                    raise RuntimeFault(exc.code, exc.public_message) from None
                if self._reader.ident is not None:
                    self._reader.join()
                self._close_read_fd()
                self._kill_group()
                # Cleanup may remove the supervisor's marker before failing.
                self._quiesced = True
            abort = abort or self._stop_reader.is_set()
            if not self._prepared_cleanup:
                self._prepare_settlement(abort=abort, remove_staging=remove_staging)
            if abort and remove_staging:
                self._discard_staging = True
            try:
                if self._discard_staging:
                    _force_rmtree(self._root)
                self._store._close_native(self._fence, self._root, self._reservation)
            except OSError:
                raise RuntimeFault("INTERNAL", "The native output could not be cleaned up") from None
            self._settled = True
            return self._failure

    def _prepare_settlement(self, *, abort: bool, remove_staging: bool) -> None:
        """Choose the outcome once so a cleanup retry cannot replay placement."""
        code = self._process.returncode
        growth = self._store._tree_bytes(self._root) - self._baseline
        failure = self._reader_failure
        over = self._killed or failure is not None or growth > 0
        if code is not None and code != 0 and growth >= self._quota:
            # The kernel file-size limit turned a bypass write into EFBIG.
            over = True
        if code is not None and code == -getattr(signal, "SIGXFSZ", 25):
            over = True
        self._store._restore_native_modes(self._fence)
        if over or abort:
            self._discard_staging = remove_staging
        else:
            try:
                self._move_output()
            except StorageError as exc:
                failure = RuntimeFault(exc.code, exc.public_message)
                over = True
                # Leave a verified parent and its conflicting entry to ordinary
                # fence cleanup. The batch has removed its own files.
                self._discard_staging = not isinstance(exc, _NativeDestinationOccupied)
        if not abort and over:
            self._failure = failure or RuntimeFault("DISK_FULL", "The configured storage is full")
        self._prepared_cleanup = True

    async def _settle(
        self, *, abort: bool, remove_staging: bool = True
    ) -> RuntimeFault | None:
        self._close_monitor()
        monitor = self._monitor
        if monitor is not None:
            monitor.cancel()
        if abort:
            self._stop_reader.set()
            self._kill_group()
        if monitor is not None:
            await asyncio.gather(monitor, return_exceptions=True)
            self._monitor = None
        # The monitor may have been cancelled while its tracked walk is still
        # running in a worker.  Do not delete/release the fence underneath it.
        await self._wait_monitor_scan()
        result = await asyncio.to_thread(
            self._settle_sync, abort=abort, remove_staging=remove_staging
        )
        if abort:
            await self._wait_supervisor()
        return result

    async def wait(self) -> int:
        """Wait for the worker, its descendants and its output to settle."""
        try:
            result = await self._wait_supervisor()
            failure = await self._settle(abort=False)
        except asyncio.CancelledError:
            await self._settle(abort=True)
            raise
        if failure is not None:
            raise failure
        return result

    async def _wait_supervisor(self) -> int:
        # asyncio's Process.wait can wait for pipe disconnection as well as
        # leader exit. The supervisor independently reaps inherited pipe
        # holders, and returncode observes its exit even with an unread pipe.
        while self._process.returncode is None:
            await asyncio.sleep(0.01)
        return self._process.returncode

    async def communicate(
        self, input: bytes | None = None
    ) -> tuple[bytes | None, bytes | None]:
        """Drain stdio while the supervisor independently reaps descendants."""
        stdio = asyncio.create_task(self._process.communicate(input))
        try:
            await self.wait()
            return await stdio
        finally:
            if not stdio.done():
                stdio.cancel()
            await asyncio.gather(stdio, return_exceptions=True)

    async def __aenter__(self) -> _NativeProcess:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if self._settled:
            return False
        if exc_type is None:
            await self.wait()
        else:
            await self._settle(abort=True)
        return False


class _StoreStagingGate:
    """A ``StagingGate`` that reserves adapter output against one store."""

    __slots__ = ("store", "root", "fence", "_closed")

    def __init__(self, store: ObjectStore, root: Path, fence: str) -> None:
        self.store = store
        self.root = Path(root)
        self.fence = fence
        self._closed = False

    def close(self) -> None:
        self._closed = True

    @contextmanager
    def write(self, size: int) -> Iterator[_PendingWrite]:
        store = self.store
        # Hold the per-fence switch lock for the whole write so a native
        # exclusion cannot begin midway through a private temp/rename and the
        # native baseline always observes either none of this write or its
        # settled bytes.
        with store.staging_write_scope(self.fence):
            store._require_ownership()
            if self._closed:
                raise StorageError("INTERNAL", "The staging area was released")
            # The native quota hides the whole fence from usage(); settling an
            # in-process write into that hidden tree would lose bytes.
            store._require_staging_write_allowed(self.fence)
            size = int(size)
            if size < 0:
                raise StorageError("INTERNAL", "The write size is not valid")
            # The reservation is taken before the adapter creates any byte, and
            # it is the same ledger placement/upload writers use, so a
            # concurrent collection or import cannot pass the quota check first.
            reservation = store._new_reservation(size)
            path = self.root / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
            pending = _PendingWrite(self, path, reservation, size)
            try:
                yield pending
            except BaseException:
                pending.abort()
                raise
            else:
                if not pending._committed:
                    pending.abort()
                    raise StorageError("INTERNAL", "The staged write was not committed")

    async def _tracked(self, func: Callable[..., Any], *args: Any) -> Any:
        store = self.store
        tracker = getattr(store, "io_tracker", None)
        if tracker is not None:
            return await tracker.run(self.fence, func, *args)
        return await asyncio.to_thread(func, *args)

    async def spawn(
        self, argv: Sequence[str], **kwargs: object
    ) -> _NativeProcess:
        """Start a native worker behind the framed output boundary.

        The whole output quota is reserved before the child exists and the
        staging tree is hidden from :meth:`ObjectStore.usage` while it runs, so
        ``usage() + reserved_bytes`` accounts for the child's possible output
        at every instant.  The child's staging tree is made read-only, and it
        receives one write descriptor (``CREATION_WORKER_OUTPUT_FD``) for
        framed artifact messages.  Core checks every frame against the quota
        before reading its payload and moves accepted files into staging only
        after the leader and the whole process group are gone.
        """
        store = self.store
        store._require_ownership()
        if self._closed:
            raise StorageError("INTERNAL", "The staging area was released")
        # Reservation, lease creation, permission sync and grant all live in
        # one tracked task.  Reject a duplicate launch before creating any
        # task so the first launch and its persisted stop intent are untouched.
        with store._native_control_lock:
            if (
                self.fence in store._native_launches
                or self.fence in store._native_active
            ):
                raise StorageError(
                    "INTERNAL",
                    "A native worker is already running for this staging area",
                )
            launch = asyncio.create_task(self._launch(argv, kwargs))
            store._native_launches[self.fence] = launch

        def launched(task: asyncio.Task[_NativeProcess]) -> None:
            with store._native_control_lock:
                if store._native_launches.get(self.fence) is task:
                    store._native_launches.pop(self.fence, None)
            if not task.cancelled():
                task.exception()

        launch.add_done_callback(launched)
        try:
            return await asyncio.shield(launch)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(store.stop_native_async(self.fence))
            except Exception:
                # Cleanup ownership remains with the fence and is retried by
                # the cancellation/shutdown path; the originating cancellation
                # still propagates so a cancelled task cannot leave an
                # unretrieved exception on the event loop.
                pass
            raise

    async def _launch(
        self, argv: Sequence[str], kwargs: Mapping[str, object]
    ) -> _NativeProcess:
        store = self.store
        read_fd = write_fd = control_read = control_write = None
        process: asyncio.subprocess.Process | None = None
        output_dir: Path | None = None
        wrapper: _NativeProcess | None = None
        reservation: _Reservation | None = None
        quota = baseline = 0

        def stopped() -> bool:
            return store._native_stop_requested(self.fence)

        try:
            if stopped():
                raise StorageError("INTERNAL", "The native launch was stopped")
            reservation, quota, baseline = await self._tracked(
                store._open_native, self.fence, self.root
            )
            if stopped():
                raise StorageError("INTERNAL", "The native launch was stopped")
            output_dir = await self._tracked(
                store._begin_native_output, self.fence, self.root
            )
            if stopped():
                raise StorageError("INTERNAL", "The native launch was stopped")
            read_fd, write_fd = os.pipe()
            control_read, control_write = os.pipe()
            provided_env = kwargs.get("env")
            base_env = dict(os.environ if provided_env is None else provided_env)
            base_env[NATIVE_OUTPUT_FD_ENV] = str(write_fd)
            base_env[NATIVE_OUTPUT_PROTOCOL_ENV] = NATIVE_OUTPUT_PROTOCOL_VERSION
            process = await _spawn_limited(
                argv, quota, kwargs, env=base_env, pass_fds=(write_fd,),
                control=control_read, lease=output_dir,
            )
            if stopped():
                raise StorageError("INTERNAL", "The native launch was stopped")
            # The supervisor is spawned but cannot start the worker until the
            # durable permission state is recorded off-loop and the grant byte
            # arrives.  Both the creation and permission sync are tracked as
            # real store I/O so shutdown cannot release the lock early.
            await self._tracked(store._permit_native_output, output_dir)
            if stopped():
                # Stop intent won while the durable permission sync was in
                # flight.  The outer cleanup denies the grant by closing the
                # control pipe and reaps the supervisor without starting a
                # child process.
                raise StorageError("INTERNAL", "The native launch was stopped")
            granted = await self._tracked(
                store._grant_native_launch, self.fence, control_write
            )
            if not granted:
                raise StorageError("INTERNAL", "The native launch was stopped")
            wrapper = _NativeProcess(
                store, self.fence, self.root, reservation, quota, baseline,
                process, read_fd, control_write, output_dir,
            )
            with store._native_control_lock:
                store._native_processes[self.fence] = wrapper
            try:
                wrapper._reader.start()
            except RuntimeError:
                await wrapper._settle(abort=True)
                raise
            wrapper._monitor = asyncio.create_task(
                wrapper._monitor_loop(), name=f"native-budget-{self.fence}"
            )
            return wrapper
        except Exception as exc:
            disk_full = isinstance(exc, OSError) and exc.errno in DISK_FULL_ERRNOS
            if process is not None:
                # Deny or stop the supervisor before removing its lease. A
                # supervisor that never received the grant byte exits without
                # spawning the worker.
                if control_write is not None and wrapper is None:
                    _close_fd(control_write)
                    control_write = None
                try:
                    await asyncio.wait_for(process.wait(), timeout=NATIVE_REAP_TIMEOUT)
                except Exception:
                    with contextlib.suppress(Exception):
                        process.kill()
                    with contextlib.suppress(Exception):
                        await process.wait()
            if reservation is not None:
                try:
                    await self._tracked(
                        store._close_native, self.fence, self.root, reservation
                    )
                except OSError:
                    with store._native_control_lock:
                        store._failed_native_launches.add(self.fence)
                    if not disk_full:
                        raise StorageError("INTERNAL", "The native output could not be cleaned up") from None
            if disk_full:
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise
        finally:
            for fd in (write_fd, control_read):
                if fd is not None:
                    _close_fd(fd)
            if wrapper is None:
                for fd in (read_fd, control_write):
                    if fd is not None:
                        _close_fd(fd)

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


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


class ObjectStore:
    def __init__(
        self,
        root: Path,
        limits: LimitsSettings,
        *,
        upload_concurrency: int = UPLOAD_CONCURRENCY,
        quarantine_max_bytes: int = QUARANTINE_MAX_BYTES,
        quarantine_max_age_seconds: int = QUARANTINE_MAX_AGE_SECONDS,
    ) -> None:
        self.root = Path(root)
        self.limits = limits
        self.objects_dir = self.root / "objects"
        self.staging_dir = self.root / "staging"
        self.quarantine_dir = self.root / "quarantine"
        #: Core-owned output area for framed native artifacts.  It is outside
        #: the directories ``usage()`` walks; the fence reservation covers its
        #: bytes until they are moved into staging after the group is reaped.
        self.native_dir = self.root / ".native"
        self.pending_dir = self.objects_dir / PENDING_DIR
        self.incoming_dir = self.objects_dir / INCOMING_DIR
        self.upload_concurrency = max(1, int(upload_concurrency))
        self.quarantine_max_bytes = max(0, int(quarantine_max_bytes))
        self.quarantine_max_age_seconds = max(0, int(quarantine_max_age_seconds))
        self._upload_semaphore: asyncio.Semaphore | None = None
        self._readers: dict[str, int] = {}
        self._pending: set[str] = set()
        # Re-entrant because capacity helpers call ``usage()`` while holding
        # the ledger lock, and ``usage()`` snapshots the active upload state
        # under the same lock.
        self._lock = threading.RLock()
        #: Set by Core's lifecycle owner (``StoreOwnership``).  Absent/None in
        #: unit tests; when present, every store mutation calls ``require()`` so
        #: a writer that lost the store cannot touch staging or placement.
        self.ownership: object | None = None
        #: Optional shared StoreIO tracker installed by Core's composition root
        #: so native lease creation/permission I/O is tracked across shutdown.
        self.io_tracker: object | None = None
        # Upload temps whose startup unlink failed and still await retry.
        self._failed_incoming: set[Path] = set()
        # Shared capacity ledger: bytes reserved for writes that are not on
        # disk yet, keyed by upload temp and by staging fence for the
        # reservations that must outlive a single call.  Every mutation that
        # can move bytes between the filesystem walk and the reservation
        # ledger bumps ``_ledger_version`` under ``_lock``.  Capacity checks
        # scan the filesystem without holding ``_lock`` and retry if the
        # version changed, so slow walks never block other loops on the lock.
        self._reserved = 0
        self._ledger_version = 0
        self._upload_reservations: dict[Path, _Reservation] = {}
        # Bytes of each active upload temp that are visible to ``usage()``.
        # The rest of the file is covered by the upload reservation until it
        # is committed, so a concurrent capacity sample never double-counts
        # or under-counts bytes while the worker is writing or syncing.
        self._upload_visible: dict[Path, int] = {}
        self._staging_reservations: dict[str, _Reservation] = {}
        # Adapter-output gates, one per live staging fence.
        self._staging_gates: dict[str, _StoreStagingGate] = {}
        # Per-fence ordering between in-process staging writes and the native
        # reservation switch.  ``_staging_versions`` changes on both edges of
        # a write so a baseline scan overlapping a write is retried.
        self._staging_write_guard = threading.Lock()
        self._staging_write_locks: dict[str, tuple[threading.RLock, int]] = {}
        self._staging_versions: dict[str, int] = {}
        # Native workers started through the gate (U02): one reservation per
        # fence (the worker's whole output quota) and the staging directories
        # whose bytes usage() must not count while that quota is reserved.
        self._native_reservations: dict[str, _Reservation] = {}
        self._native_excluded: dict[Path, int] = {}
        self._native_processes: dict[str, _NativeProcess] = {}
        self._native_launches: dict[str, asyncio.Task[_NativeProcess]] = {}
        self._failed_native_launches: set[str] = set()
        self._native_stop_intents: set[str] = set()
        # Control-state lock is deliberately separate from the capacity
        # ledger lock (``_lock``) and never held across filesystem walks.
        self._native_control_lock = threading.RLock()
        self._native_active: set[str] = set()
        # Per-fence ordering locks between persisted cancellation and grant.
        self._native_order_guard = threading.Lock()
        self._native_order_locks: dict[str, tuple[threading.Lock, int]] = {}
        # Kept for the legacy no-fence helper; new ordering is per fence.
        self._native_grant_lock = threading.Lock()
        self._failed_launch_cleanup = threading.Lock()
        # Original staging permissions to restore once a native child is gone,
        # and the Core-owned output directory for each live fence.
        self._native_modes: dict[str, list[tuple[tuple[str, ...], os.stat_result]]] = {}
        self._native_output: dict[str, Path] = {}
        # ``usage()`` snapshots the exclusion set without the ledger lock, so
        # the set has its own lock.  It is always taken after ``_lock`` and
        # never takes ``_lock``, so there is no lock-order cycle.
        self._native_lock = threading.Lock()

    # -- layout ---------------------------------------------------------
    def ensure_layout(self) -> None:
        for directory in (
            self.root,
            self.objects_dir,
            self.staging_dir,
            self.quarantine_dir,
            self.native_dir,
            self.pending_dir,
            self.incoming_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def object_path(self, key: str) -> Path:
        if not KEY_PATTERN.fullmatch(key):
            raise StorageError("INTERNAL", "The object key is not valid")
        return self.objects_dir / key[:2] / key

    def new_staging(self, fence: str) -> Path:
        if not FENCE_PATTERN.match(fence) or fence in (".", ".."):
            raise StorageError("INTERNAL", "The staging fence is not valid")
        self.staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.staging_dir / fence
        path.mkdir(mode=0o700, exist_ok=False)
        # Adapter output below this directory is reserved against the shared
        # ledger before it is written (T02).
        gate = _StoreStagingGate(self, path, fence)
        self._staging_gates[fence] = gate
        register_staging_limit(path, gate)
        return path

    def staging_path(self, fence: str) -> Path:
        return self.staging_dir / fence

    # -- bounded upload intake -----------------------------------------
    def upload_semaphore(self) -> asyncio.Semaphore:
        if self._upload_semaphore is None:
            self._upload_semaphore = asyncio.Semaphore(self.upload_concurrency)
        return self._upload_semaphore

    def new_upload_temp(self, declared_bytes: int | None = None) -> tuple[Path, int]:
        """Create a private upload temp, reserving ``declared_bytes`` first."""
        self._require_ownership()
        self.incoming_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        reservation = self._new_reservation(max(0, int(declared_bytes or 0)))
        path = self.incoming_dir / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
        with self._lock:
            self._upload_reservations[path] = reservation
            # No byte of the new file is visible to the capacity walk yet;
            # the reservation covers the whole declared length.
            self._upload_visible[path] = 0
            self._ledger_version += 1
        try:
            descriptor = os.open(
                path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            try:
                os.fchmod(descriptor, 0o600)
            except OSError:
                os.close(descriptor)
                _unlink(path)
                raise
        except BaseException:
            with self._lock:
                self._upload_reservations.pop(path, None)
                self._upload_visible.pop(path, None)
                self._ledger_version += 1
            reservation.release()
            raise
        return path, descriptor

    def reserve_upload_bytes(self, path: Path, size: int) -> None:
        """Reserve room for the next body frame before it is written."""
        self._require_ownership()
        reservation = self._upload_reservation(path)
        if reservation is not None:
            reservation.ensure(size, step=UPLOAD_RESERVE_STEP)

    def commit_upload_bytes(self, path: Path, size: int) -> None:
        """Move ``size`` uploaded bytes from the reservation into ``usage()``.

        The visible count and the reserved amount change under the ledger
        lock, so a concurrent capacity sample sees the same total before,
        during and after the worker writes the frame.
        """
        self._require_ownership()
        size = int(size)
        if size <= 0:
            return
        key = Path(path)
        with self._lock:
            reservation = self._upload_reservations.get(key)
            if reservation is None or reservation._released:
                raise StorageError("INTERNAL", "An upload reservation is missing")
            if size > reservation._amount:
                raise StorageError("INTERNAL", "A write exceeded its reservation")
            reservation._amount -= size
            self._reserved -= size
            self._upload_visible[key] = self._upload_visible.get(key, 0) + size
            self._ledger_version += 1

    def discard_upload(self, path: Path) -> None:
        """Remove an upload temp; surface unlink failures to the retry tracker."""
        self._require_ownership()
        key = Path(path)
        try:
            os.unlink(key)
        except FileNotFoundError:
            pass
        except OSError:
            # Keep the reservation and visibility state: the file is still on
            # disk and the caller must retain the cleanup for a later retry.
            raise
        self._release_upload(key)

    def cleanup_incoming(self) -> int:
        if not self.incoming_dir.exists():
            return 0
        with self._lock:
            failed = set(self._failed_incoming)
        removed = 0
        for entry in self.incoming_dir.iterdir():
            if entry.is_file() and not entry.is_symlink():
                try:
                    os.unlink(entry)
                except OSError:
                    failed.add(entry)
                    continue
                self._release_upload(entry)
                failed.discard(entry)
                removed += 1
        remaining = set()
        for path in failed:
            try:
                if path.is_file() and not path.is_symlink():
                    remaining.add(path)
            except OSError:
                continue
        with self._lock:
            self._failed_incoming = remaining
        return removed

    def take_failed_incoming(self) -> tuple[Path, ...]:
        """Return recovered upload temps that still await tracked removal."""
        with self._lock:
            failed = tuple(sorted(self._failed_incoming))
            self._failed_incoming.clear()
        return failed

    # -- capacity -------------------------------------------------------
    def usage(self) -> int:
        """Settled bytes the store holds: objects, intake, staging, quarantine.

        Placement temps (``objects/<xx>/.tmp-*``), adapter output still being
        written below a staging fence (a staging ``.tmp-*`` file) and private
        input copies still under a temp name are owned by a reservation until
        the rename settles them, so they are counted from the ledger instead.
        Counting them here as well would charge one byte twice, and counting a
        temp that is renamed mid-walk would lose it entirely.  Upload intake
        keeps its name for its whole life; only the committed (visible) bytes
        are counted here and the rest stay in the upload reservation until the
        worker commits the frame, so the combined total is constant across a
        write or sync.  Every other worker-written byte in staging is charged
        as soon as it lands.

        A native worker's staging tree is hidden while its whole output quota
        is reserved (U02): ``reserved_bytes`` already carries that quota and
        the bytes the fence held before the spawn, so counting the child's
        bytes as well would charge them twice.
        """
        total = 0
        with self._native_lock:
            excluded = set(self._native_excluded)
        with self._lock:
            upload_visible = dict(self._upload_visible)
        for base in (self.objects_dir, self.staging_dir):
            if not base.exists():
                continue
            for directory, dirnames, files in os.walk(base):
                dirnames[:] = [name for name in dirnames if not name.startswith(".")]
                path = Path(directory)
                if excluded and path.resolve() in excluded:
                    # The native worker's quota is in the ledger; skip the
                    # whole tree it is writing into.
                    dirnames[:] = []
                    continue
                if path == self.incoming_dir:
                    # Intake keeps its name for the whole upload, so the walk
                    # always sees the bytes the ledger materialised.
                    reserved_temp = False
                else:
                    # Placement temps and staging temps (``write_artifact`` or
                    # the private input copy) hold a ledger reservation until
                    # their rename settles them.
                    reserved_temp = True
                for name in files:
                    if reserved_temp and name.startswith(TEMP_PREFIX):
                        continue
                    path = Path(directory) / name
                    try:
                        size = os.lstat(path).st_size
                    except OSError:
                        continue
                    if path in upload_visible:
                        total += min(size, upload_visible[path])
                    else:
                        total += size
        if self.quarantine_dir.exists():
            for directory, dirnames, files in os.walk(self.quarantine_dir):
                dirnames[:] = [name for name in dirnames if not name.startswith(".")]
                for name in files:
                    try:
                        total += os.lstat(os.path.join(directory, name)).st_size
                    except OSError:
                        continue
        return total

    @property
    def reserved_bytes(self) -> int:
        """Bytes a writer owns that :meth:`usage` does not count yet."""
        with self._lock:
            return self._reserved

    def capacity_used(self) -> int:
        """``usage() + reserved_bytes`` as one consistent ledger reading.

        The filesystem walk runs outside ``_lock``.  Every ledger mutation
        bumps ``_ledger_version`` under the lock; when the version is stable
        across the walk the reading cannot have straddled a rename or upload
        commit, otherwise the walk is repeated.
        """
        while True:
            with self._lock:
                version = self._ledger_version
            used = self.usage()
            with self._lock:
                if self._ledger_version == version:
                    return used + self._reserved

    def _check_capacity(self, additional: int) -> None:
        if additional <= 0:
            return
        budget = self.limits.store_bytes - self.limits.reserve_bytes
        if self.usage() + additional > budget:
            raise StorageError("DISK_FULL", "The configured storage is full")
        if free_bytes(self.root) < additional + self.limits.reserve_bytes:
            raise StorageError("DISK_FULL", "The data filesystem is full")

    def _require_ownership(self) -> None:
        """Abort a store mutation from a writer that no longer owns the store.

        Core's lifecycle owner installs a ``StoreOwnership`` (see W1); unit
        tests and fake plans leave the attribute unset.  The check is additive
        and deliberately duck-typed so ``studio.storage`` never imports
        ``studio.core.container``.
        """
        ownership = self.ownership
        if ownership is not None:
            ownership.require()

    def _new_reservation(self, amount: int = 0) -> _Reservation:
        reservation = _Reservation(self)
        if amount > 0:
            reservation.ensure(amount)
        return reservation

    def _extend(self, reservation: _Reservation, extra: int, *, probe: bool = False) -> bool:
        """Reserve ``extra`` more bytes atomically against ``usage()``.

        The filesystem walk and free-space query run without ``_lock``.  The
        reservation is committed only if ``_ledger_version`` is unchanged
        since the walk began, which makes concurrent capacity decisions
        serialise on a short in-memory critical section instead of on disk
        I/O.  A concurrent ledger change simply retries the walk.
        """
        extra = int(extra)
        while True:
            with self._lock:
                if reservation._released:
                    raise StorageError("INTERNAL", "A storage reservation was released")
                if extra <= 0:
                    return True
                version = self._ledger_version
            used = self.usage()
            free = free_bytes(self.root)
            with self._lock:
                if reservation._released:
                    raise StorageError("INTERNAL", "A storage reservation was released")
                if self._ledger_version != version:
                    continue
                budget = self.limits.store_bytes - self.limits.reserve_bytes
                if used + self._reserved + extra > budget:
                    if probe:
                        return False
                    raise StorageError("DISK_FULL", "The configured storage is full")
                if free < self._reserved + extra + self.limits.reserve_bytes:
                    if probe:
                        return False
                    raise StorageError("DISK_FULL", "The data filesystem is full")
                reservation._amount += extra
                self._reserved += extra
                self._ledger_version += 1
                return True

    def _materialise(self, reservation: _Reservation, size: int) -> None:
        with self._lock:
            if reservation._released:
                raise StorageError("INTERNAL", "A storage reservation was released")
            if size > reservation._amount:
                raise StorageError("INTERNAL", "A write exceeded its reservation")
            reservation._amount -= size
            self._reserved -= size
            self._ledger_version += 1

    def _settle(self, reservation: _Reservation, size: int) -> None:
        """Drop ``size`` bytes that are now visible under their final name.

        Called only after the rename succeeded, while the ledger lock is free,
        so a concurrent capacity walk either still sees the bytes reserved or
        already sees the settled file; it can never miss both.
        """
        with self._lock:
            if reservation._released:
                raise StorageError("INTERNAL", "A storage reservation was released")
            if size > reservation._amount:
                raise StorageError("INTERNAL", "A write exceeded its reservation")
            reservation._amount -= size
            self._reserved -= size
            self._ledger_version += 1

    def _release(self, reservation: _Reservation) -> None:
        with self._lock:
            if reservation._released:
                return
            reservation._released = True
            self._reserved -= reservation._amount
            reservation._amount = 0
            self._ledger_version += 1

    def _settle_rename(
        self,
        reservation: _Reservation,
        size: int,
        temp: Path,
        target: Path,
    ) -> None:
        """Settle ``size`` bytes and publish ``temp`` as ``target`` atomically.

        The rename and the ledger move happen under the same lock, so a
        concurrent capacity check sees either the reservation (private temp) or
        the settled staging file, never both and never neither.  A failed
        rename puts the reservation back for the caller to release.
        """
        size = int(size)
        with self._lock:
            if reservation._released:
                raise StorageError("INTERNAL", "A storage reservation was released")
            if size > reservation._amount:
                raise StorageError("INTERNAL", "A write exceeded its reservation")
            reservation._amount -= size
            self._reserved -= size
            self._ledger_version += 1
            try:
                os.replace(temp, target)
            except OSError as exc:
                reservation._amount += size
                self._reserved += size
                self._ledger_version += 1
                if exc.errno in (28, 122):
                    raise StorageError("DISK_FULL", "The data filesystem is full") from None
                raise StorageError(
                    "ARTIFACT_INVALID", "An artifact could not be stored"
                ) from None
        try:
            _fsync_dir(target.parent)
        except OSError as exc:
            _unlink(target)
            if exc.errno in (28, 122):
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise StorageError("ARTIFACT_INVALID", "An artifact could not be stored") from None

    def _upload_reservation(self, path: Path) -> _Reservation | None:
        with self._lock:
            return self._upload_reservations.get(Path(path))

    def _release_upload(self, path: Path) -> None:
        key = Path(path)
        with self._lock:
            reservation = self._upload_reservations.pop(key, None)
            self._upload_visible.pop(key, None)
            self._ledger_version += 1
        if reservation is not None:
            reservation.release()

    def _release_staging(self, fence: str) -> None:
        with self._lock:
            reservation = self._staging_reservations.pop(fence, None)
            if reservation is not None:
                self._ledger_version += 1
        if reservation is not None:
            reservation.release()

    @contextmanager
    def staging_write_order(self, fence: str) -> Iterator[None]:
        """Serialise one fence's in-process writes with its native switch."""
        with self._staging_write_guard:
            existing = self._staging_write_locks.get(fence)
            if existing is None:
                lock = threading.RLock()
                count = 0
            else:
                lock, count = existing
            self._staging_write_locks[fence] = (lock, count + 1)
        entered = False
        try:
            lock.acquire()
            entered = True
            yield
        finally:
            if entered:
                lock.release()
            with self._staging_write_guard:
                current = self._staging_write_locks.get(fence)
                if current is not None:
                    current_lock, current_count = current
                    if current_count <= 1:
                        self._staging_write_locks.pop(fence, None)
                    else:
                        self._staging_write_locks[fence] = (
                            current_lock,
                            current_count - 1,
                        )

    @contextmanager
    def staging_write_scope(self, fence: str) -> Iterator[None]:
        """Order one fence write and bump its mutation generation on both edges."""
        with self.staging_write_order(fence):
            self._note_staging_write(fence)
            try:
                yield
            finally:
                self._note_staging_write(fence)

    def _note_staging_write(self, fence: str) -> None:
        with self._lock:
            self._staging_versions[fence] = self._staging_versions.get(fence, 0) + 1

    def _require_staging_write_allowed(self, fence: str) -> None:
        """Refuse an in-process staging mutation after native exclusion started."""
        with self._lock:
            reserved = fence in self._native_reservations
        if reserved:
            raise StorageError(
                "INTERNAL", "The staging area is reserved by a native worker"
            )

    # -- native worker budget (U02) -------------------------------------
    @staticmethod
    def _tree_bytes(root: Path) -> int:
        """Bytes below ``root`` right now; the native worker monitor's metric.

        Every file counts, including ``.tmp-`` names and dot directories: a
        worker must not be able to hide output from the quota by its name.
        """
        total = 0
        for directory, _dirnames, files in os.walk(root):
            for name in files:
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    continue
        return total

    def _open_native(self, fence: str, root: Path) -> tuple[_Reservation, int, int]:
        """Reserve one native worker's whole output quota before it starts.

        Returns the reservation, the child's output quota and the bytes the
        fence already held.  The exclusion hides the whole fence from
        ``usage()``, so the ledger reservation covers the existing bytes as
        well as the quota: the switch neither loses nor double-counts a byte.

        A same-fence in-process write holds ``staging_write_order`` for its
        whole lifetime.  The baseline scan runs outside that lock, but the
        fence's staging version is snapshotted before the scan and checked
        again while switching the fence to excluded under the lock; any write
        that overlapped the scan forces a rescan.  Once the switch commits, a
        later write acquires the ordering lock, observes the native
        reservation and is refused before touching the tree.  The ledger
        version provides the same optimistic retry for unrelated fences'
        writes and reservations without holding ``_lock`` across disk I/O.
        """
        self._require_ownership()
        if self._native_stop_requested(fence):
            raise StorageError("INTERNAL", "The native launch was stopped")
        while True:
            self._require_ownership()
            if self._native_stop_requested(fence):
                raise StorageError("INTERNAL", "The native launch was stopped")
            with self._lock:
                if fence in self._native_reservations:
                    raise StorageError(
                        "INTERNAL",
                        "A native worker is already running for this staging area",
                    )
                if self._native_stop_requested(fence):
                    raise StorageError("INTERNAL", "The native launch was stopped")
                staging_version = self._staging_versions.get(fence, 0)
            # Scanning the target staging tree can be slow real filesystem I/O;
            # keep it outside the ledger lock and write-order lock so another
            # lane's reservation or another fence's write is not serialised.
            baseline = self._tree_bytes(root)
            restart_baseline = False
            while True:
                self._require_ownership()
                if self._native_stop_requested(fence):
                    raise StorageError("INTERNAL", "The native launch was stopped")
                with self._lock:
                    ledger_version = self._ledger_version
                used = self.usage()
                free = free_bytes(self.root)
                self._require_ownership()
                with self.staging_write_order(fence):
                    with self._lock:
                        if fence in self._native_reservations:
                            raise StorageError(
                                "INTERNAL",
                                "A native worker is already running for this staging area",
                            )
                        if self._native_stop_requested(fence):
                            raise StorageError("INTERNAL", "The native launch was stopped")
                        if self._staging_versions.get(fence, 0) != staging_version:
                            restart_baseline = True
                        elif self._ledger_version == ledger_version:
                            budget = self.limits.store_bytes - self.limits.reserve_bytes
                            quota = min(
                                int(self.limits.max_job_bytes),
                                budget - used - self._reserved,
                            )
                            if quota <= 0:
                                raise StorageError("DISK_FULL", "The configured storage is full")
                            amount = baseline + quota
                            if free < self._reserved + amount + self.limits.reserve_bytes:
                                raise StorageError(
                                    "DISK_FULL", "The data filesystem is full"
                                )
                            reservation = _Reservation(self)
                            reservation._amount = amount
                            self._reserved += amount
                            self._ledger_version += 1
                            self._native_reservations[fence] = reservation
                            key = Path(root).resolve()
                            with self._native_lock:
                                self._native_excluded[key] = (
                                    self._native_excluded.get(key, 0) + 1
                                )
                            with self._native_control_lock:
                                self._native_active.add(fence)
                            return reservation, quota, baseline
                if restart_baseline:
                    break
            if restart_baseline:
                continue

    def _begin_native_output(self, fence: str, root: Path) -> Path:
        """Create the private output area and make the child's staging read-only.

        The lease directory is built in a temporary sibling and renamed into
        place only after its explicit pre-launch state is durable.  A stop
        before that rename leaves only a safely removable temporary directory;
        a stop afterwards leaves a lease whose ``.prepared`` marker proves no
        launch permission was ever recorded.  The supervisor cannot start the
        worker until the marker is atomically moved to ``.permitted`` and the
        control pipe receives the grant byte.
        """
        self.native_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        output = self.native_dir / fence
        temporary = self.native_dir / f"{NEW_NATIVE_PREFIX}{fence}-{uuid.uuid4().hex}"
        temporary.mkdir(mode=0o700)
        try:
            descriptor = os.open(
                temporary / NATIVE_PREPARED,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            try:
                _write_all(descriptor, b"prepared\n")
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            directory = os.open(temporary, DIRECTORY_FLAGS)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            parent = os.open(self.native_dir, DIRECTORY_FLAGS)
            try:
                _rename_noreplace(parent, temporary.name, parent, output.name)
                os.fsync(parent)
            finally:
                os.close(parent)
        except BaseException:
            with contextlib.suppress(OSError):
                _force_rmtree(temporary)
            raise
        with self._lock:
            self._native_output[fence] = output
        # ``Path.touch`` remains the creation point for the supervised proof
        # file so the capacity/cleanup fault injection remains observable.
        (output / NATIVE_ACTIVE).touch(exist_ok=False)
        directory = os.open(output, DIRECTORY_FLAGS)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        saved = _make_tree_readonly(root)
        with self._lock:
            self._native_modes[fence] = saved
        return output

    def _permit_native_output(self, output: Path) -> None:
        """Durably record launch permission before the supervisor is granted."""
        directory = os.open(output, DIRECTORY_FLAGS)
        try:
            _rename_noreplace(directory, NATIVE_PREPARED, directory, NATIVE_PERMITTED)
            os.fsync(directory)
        finally:
            os.close(directory)

    def _restore_native_modes(self, fence: str) -> None:
        with self._lock:
            saved = self._native_modes.pop(fence, None)
        if saved:
            _restore_tree_modes(self.staging_dir / fence, saved)

    def _remove_native_output(self, fence: str) -> None:
        with self._lock:
            output = self._native_output.get(fence)
        if output is not None:
            retired = self.native_dir / (RETIRED_NATIVE_PREFIX + fence)
            if output != retired:
                self._retire_native_lease(output, retired)
                with self._lock:
                    self._native_output[fence] = retired
            self._delete_retired_native(retired)
            with self._lock:
                self._native_output.pop(fence, None)

    def _retire_native_lease(self, lease: Path, retired: Path) -> None:
        """Persist the verified lease's state in the parent before deleting its contents."""
        descriptor = os.open(self.native_dir, DIRECTORY_FLAGS)
        try:
            _rename_noreplace(descriptor, lease.name, descriptor, retired.name)
        finally:
            os.close(descriptor)

    def _delete_retired_native(self, retired: Path) -> None:
        # A crash after rename or a failed fsync can leave the retire pending.
        # Flush the parent before starting (or resuming) destructive cleanup.
        descriptor = os.open(self.native_dir, DIRECTORY_FLAGS)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _force_rmtree(retired)

    def _request_native_stop(self, fence: str) -> None:
        with self._native_control_lock:
            self._native_stop_intents.add(fence)

    def request_native_stop(self, fence: str) -> None:
        """Record persisted cancellation intent before any later launch grant."""
        self._request_native_stop(fence)

    def clear_native_stop_intent(self, fence: str) -> None:
        with self._native_control_lock:
            if (
                fence in self._native_launches
                or fence in self._native_active
            ):
                return
            self._native_stop_intents.discard(fence)

    def _native_stop_requested(self, fence: str) -> bool:
        with self._native_control_lock:
            return fence in self._native_stop_intents

    @contextmanager
    def native_cancel_order(self, fence: str | None = None) -> Iterator[None]:
        """Legacy no-fence guard; new cancellation ordering is per fence."""
        if fence is not None:
            with self.native_fence_cancel_order(fence):
                yield
            return
        with self._native_grant_lock:
            yield

    @contextmanager
    def native_fence_cancel_order(self, fence: str) -> Iterator[None]:
        """Serialise persisted cancellation and grant for one fence only."""
        with self._native_order_guard:
            existing = self._native_order_locks.get(fence)
            if existing is None:
                lock = threading.Lock()
                count = 0
            else:
                lock, count = existing
            self._native_order_locks[fence] = (lock, count + 1)
        entered = False
        try:
            lock.acquire()
            entered = True
            yield
        finally:
            if entered:
                lock.release()
            with self._native_order_guard:
                current = self._native_order_locks.get(fence)
                if current is not None:
                    current_lock, current_count = current
                    if current_count <= 1:
                        self._native_order_locks.pop(fence, None)
                    else:
                        self._native_order_locks[fence] = (
                            current_lock,
                            current_count - 1,
                        )

    def _grant_native_launch(self, fence: str, control_write: int) -> bool:
        """Send the grant only if no stop intent won the same-fence boundary."""
        with self.native_fence_cancel_order(fence):
            with self._native_control_lock:
                if fence in self._native_stop_intents:
                    return False
                _write_all(control_write, b"L")
                return True

    def stop_native(self, fence: str) -> None:
        """Stop a fence without cleaning other staging or releasing an unverified lease."""
        self._stop_native(fence, remove_staging=False)

    def _stop_native(self, fence: str, *, remove_staging: bool) -> None:
        with self._native_control_lock:
            if (
                fence in self._native_launches
                or fence in self._native_active
            ):
                self._native_stop_intents.add(fence)
            process = self._native_processes.get(fence)
            launch_failed = fence in self._failed_native_launches
        with self._lock:
            reservation = self._native_reservations.get(fence)
        if process is not None:
            process._settle_sync(abort=True, remove_staging=remove_staging)
        elif reservation is not None:
            if not launch_failed:
                raise StorageError("CLEANUP_UNVERIFIED", "A native worker is still starting")
            # A failed launch has no process wrapper to serialize its cleanup.
            with self._failed_launch_cleanup:
                with self._lock:
                    if self._native_reservations.get(fence) is not reservation:
                        return
                try:
                    if remove_staging:
                        _force_rmtree(self.staging_dir / fence)
                    self._close_native(fence, self.staging_dir / fence, reservation)
                except OSError:
                    raise StorageError(
                        "CLEANUP_UNVERIFIED", "The native worker could not be recovered"
                    ) from None

    async def stop_native_async(self, fence: str) -> None:
        with self._native_control_lock:
            if (
                fence in self._native_launches
                or fence in self._native_active
            ):
                # Publish stop intent before waiting on launch I/O so a launch
                # still completing permission sync suppresses its grant.
                self._native_stop_intents.add(fence)
            launch = self._native_launches.get(fence)
        if launch is not None:
            await asyncio.gather(asyncio.shield(launch), return_exceptions=True)
        with self._native_control_lock:
            process = self._native_processes.get(fence)
            active = fence in self._native_active
        if process is not None:
            await process._settle(abort=True, remove_staging=False)
        elif active:
            await asyncio.to_thread(self.stop_native, fence)

    async def drain_native(self) -> None:
        with self._lock:
            fences = tuple(self._native_reservations)
        outcomes = await asyncio.gather(
            *(self.stop_native_async(fence) for fence in fences),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome

    def stop_all_native(self) -> None:
        with self._lock:
            fences = tuple(self._native_reservations)
        for fence in fences:
            self.stop_native(fence)

    @staticmethod
    def _native_marker(directory: Path, name: str) -> bool:
        try:
            info = os.lstat(directory / name)
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1

    def recover_native(self) -> None:
        """Verify and clean old leases while the caller holds the data-root lock."""
        try:
            mode = self.native_dir.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(mode):
            raise StorageError("CLEANUP_UNVERIFIED", "The native lease could not be verified")
        for entry in tuple(self.native_dir.iterdir()):
            if entry.name.startswith(NEW_NATIVE_PREFIX):
                # An interrupted lease construction: no supervisor ever knew
                # this path, so the temporary directory is safe to remove.
                try:
                    mode = entry.lstat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(mode):
                    raise StorageError(
                        "CLEANUP_UNVERIFIED", "The native lease could not be verified"
                    )
                self._delete_retired_native(entry)
            else:
                self._recover_native_fence(entry)

    def _recover_native_fence(self, entry: Path) -> None:
        try:
            mode = entry.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(mode):
            raise StorageError("CLEANUP_UNVERIFIED", "The native lease could not be verified")
        if entry.name.startswith(RETIRED_NATIVE_PREFIX):
            fence = entry.name[len(RETIRED_NATIVE_PREFIX):]
            if not FENCE_PATTERN.fullmatch(fence):
                raise StorageError("CLEANUP_UNVERIFIED", "The native lease could not be verified")
            gate = staging_limit(self.staging_dir / fence)
            if isinstance(gate, _StoreStagingGate):
                gate.store.stop_native(fence)
                if not entry.exists():
                    return
            self._delete_retired_native(entry)
            return
        fence = entry.name
        if not FENCE_PATTERN.fullmatch(fence):
            raise StorageError("CLEANUP_UNVERIFIED", "The native lease could not be verified")
        retired = self.native_dir / (RETIRED_NATIVE_PREFIX + fence)
        gate = staging_limit(self.staging_dir / fence)
        if isinstance(gate, _StoreStagingGate):
            # In-process ObjectStore restart fixtures can have a predecessor
            # reader even after worker exit.
            gate.store.stop_native(fence)
            if not entry.exists():
                return
        if (
            not self._native_marker(entry, NATIVE_REAPED)
            and self._native_marker(entry, NATIVE_PREPARED)
            and not self._native_marker(entry, NATIVE_PERMITTED)
        ):
            # The durable pre-launch state proves the supervisor was never
            # granted permission to start a worker.  Any lingering supervisor
            # can only observe EOF and exit without spawning.
            self._retire_native_lease(entry, retired)
            self._delete_retired_native(retired)
            return
        _await_native_reap(entry)
        self._retire_native_lease(entry, retired)
        self._delete_retired_native(retired)

    @property
    def native_active(self) -> bool:
        with self._native_control_lock:
            return bool(self._native_active)

    def native_active_for(self, fence: str) -> bool:
        with self._native_control_lock:
            return fence in self._native_active or fence in self._native_launches

    def _close_native(
        self, fence: str, root: Path, reservation: _Reservation
    ) -> None:
        """Settle one native reservation: count the real bytes again."""
        self._restore_native_modes(fence)
        self._remove_native_output(fence)
        with self._lock:
            owned = self._native_reservations.get(fence) is reservation
            if owned:
                self._native_reservations.pop(fence, None)
                key = Path(root).resolve()
                with self._native_lock:
                    remaining = self._native_excluded.get(key, 0) - 1
                    if remaining > 0:
                        self._native_excluded[key] = remaining
                    else:
                        self._native_excluded.pop(key, None)
            if owned or not reservation._released:
                self._ledger_version += 1
            if not reservation._released:
                reservation._released = True
                self._reserved -= reservation._amount
                reservation._amount = 0
        with self._native_control_lock:
            if owned:
                self._native_processes.pop(fence, None)
                self._failed_native_launches.discard(fence)
                self._native_active.discard(fence)

    def _release_native(self, fence: str) -> None:
        """Drop a fence's native reservation and exclusion (cleanup/restart)."""
        self.stop_native(fence)
        with self._lock:
            reservation = self._native_reservations.pop(fence, None)
            key = Path(self.staging_dir / fence).resolve()
            with self._native_lock:
                self._native_excluded.pop(key, None)
            self._ledger_version += 1
            if reservation is not None and not reservation._released:
                reservation._released = True
                self._reserved -= reservation._amount
                reservation._amount = 0
        with self._native_control_lock:
            self._native_processes.pop(fence, None)
            self._native_active.discard(fence)
        # Full staging cleanup is an authorized terminal boundary; only clear
        # here when no launch/active state remains (the guard re-checks).
        self.clear_native_stop_intent(fence)

    def _release_all_native(self) -> None:
        self.stop_all_native()
        with self._lock:
            reservations = list(self._native_reservations.values())
            fences = tuple(self._native_reservations)
            self._native_reservations.clear()
            with self._native_lock:
                self._native_excluded.clear()
            self._ledger_version += 1
            for reservation in reservations:
                if not reservation._released:
                    reservation._released = True
                    self._reserved -= reservation._amount
                    reservation._amount = 0
        with self._native_control_lock:
            self._native_processes.clear()
            self._native_active.clear()
        for fence in fences:
            self.clear_native_stop_intent(fence)

    def _close_staging_gate(self, fence: str) -> None:
        gate = self._staging_gates.pop(fence, None)
        if gate is None:
            return
        gate.close()
        unregister_staging_limit(gate.root)
        with self._lock:
            self._staging_versions.pop(fence, None)

    def _close_all_staging_gates(self) -> None:
        for fence in list(self._staging_gates):
            self._close_staging_gate(fence)
        # A previous owner's process-local gate for this root may survive an
        # in-process restart simulation; staging-wide cleanup retires it too.
        unregister_staging_tree(self.staging_dir)

    def _release_all_staging(self) -> None:
        with self._lock:
            reservations = list(self._staging_reservations.values())
            self._staging_reservations.clear()
            self._ledger_version += 1
        for reservation in reservations:
            reservation.release()

    def _reset_reservations(self) -> None:
        """Drop in-process reservations; startup recovery owns the bytes."""
        self.recover_native()
        self._close_all_staging_gates()
        with self._lock:
            reservations = list(self._upload_reservations.values())
            reservations.extend(self._staging_reservations.values())
            self._upload_reservations.clear()
            self._upload_visible.clear()
            self._staging_reservations.clear()
            self._ledger_version += 1
        for reservation in reservations:
            reservation.release()
        self._release_all_native()

    # -- staging cleanup ------------------------------------------------
    def cleanup_staging(self, fence: str) -> None:
        if not FENCE_PATTERN.match(fence):
            return
        # Stop the whole group before removing the tree or restoring the
        # permissions, so a descendant cannot recreate the fence afterwards.
        self._stop_native(fence, remove_staging=True)
        self._recover_native_fence(self.native_dir / fence)
        self._recover_native_fence(self.native_dir / (RETIRED_NATIVE_PREFIX + fence))
        self._close_staging_gate(fence)
        # Retire a gate another in-process owner registered for this fence.
        unregister_staging_limit(self.staging_dir / fence)
        _force_rmtree(self.staging_dir / fence)
        self._release_staging(fence)
        self._release_native(fence)

    def cleanup_all_staging(self) -> int:
        self.recover_native()
        self._close_all_staging_gates()
        self.stop_all_native()
        if not self.staging_dir.exists():
            self._release_all_staging()
            self._release_all_native()
            return 0
        removed = 0
        for entry in self.staging_dir.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                _force_rmtree(entry)
                removed += 1
        # The trees are gone before the native exclusion is lifted, so no
        # capacity sample counts bytes that are about to be removed.
        self._release_all_staging()
        self._release_all_native()
        return removed

    # -- stable staging access -----------------------------------------
    @staticmethod
    def _parts(relative: str) -> tuple[str, ...]:
        if not relative or "\x00" in relative or "\\" in relative:
            raise StorageError("ARTIFACT_INVALID", "An artifact path is not valid")
        pure = PurePosixPath(relative)
        if pure.is_absolute() or any(part in ("..", "", ".") for part in pure.parts):
            raise StorageError("ARTIFACT_INVALID", "An artifact path is not valid")
        return tuple(pure.parts)

    @classmethod
    def _open_stable(cls, staging: Path, relative: str) -> tuple[int, os.stat_result]:
        """Open ``relative`` below ``staging`` through directory descriptors."""
        parts = cls._parts(relative)
        flags_dir = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        flags_file = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            current = os.open(staging, flags_dir)
        except OSError:
            raise StorageError("ARTIFACT_INVALID", "The staging area is unavailable") from None
        try:
            for part in parts[:-1]:
                try:
                    following = os.open(part, flags_dir, dir_fd=current)
                except OSError:
                    raise StorageError(
                        "ARTIFACT_INVALID", "An artifact path is not valid"
                    ) from None
                os.close(current)
                current = following
            try:
                descriptor = os.open(parts[-1], flags_file, dir_fd=current)
            except OSError:
                raise StorageError("ARTIFACT_INVALID", "An artifact is missing") from None
        except BaseException:
            os.close(current)
            raise
        try:
            info = os.fstat(descriptor)
        except OSError:
            os.close(descriptor)
            raise StorageError("ARTIFACT_INVALID", "An artifact is missing") from None
        if not stat.S_ISREG(info.st_mode):
            os.close(descriptor)
            raise StorageError("ARTIFACT_INVALID", "An artifact is not a regular file")
        if info.st_nlink != 1:
            os.close(descriptor)
            raise StorageError("ARTIFACT_INVALID", "A linked artifact was rejected")
        if info.st_uid != os.geteuid():
            os.close(descriptor)
            raise StorageError("ARTIFACT_INVALID", "An artifact has an unexpected owner")
        if info.st_mode & 0o002:
            os.close(descriptor)
            raise StorageError("ARTIFACT_INVALID", "An artifact has unsafe permissions")
        if info.st_size <= 0:
            os.close(descriptor)
            raise StorageError("ARTIFACT_INVALID", "An artifact is empty")
        return descriptor, info

    # -- placement ------------------------------------------------------
    def _copy_fd_to_temp(
        self,
        source_fd: int,
        expected_bytes: int,
        reservation: _Reservation | None = None,
    ) -> tuple[str, Path, Path, int, str]:
        self._require_ownership()
        key = str(uuid.uuid4())
        target = self.object_path(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = target.parent / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
        digest = hashlib.sha256()
        written = 0
        descriptor = os.open(
            temp,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        try:
            os.lseek(source_fd, 0, os.SEEK_SET)
            while True:
                chunk = os.read(source_fd, CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > expected_bytes:
                    raise StorageError("ARTIFACT_INVALID", "An artifact changed while being copied")
                digest.update(chunk)
                _write_all(descriptor, chunk)
            os.fsync(descriptor)
        except StorageError:
            os.close(descriptor)
            _unlink(temp)
            _rmdir_if_empty(target.parent)
            raise
        except OSError as exc:
            os.close(descriptor)
            _unlink(temp)
            _rmdir_if_empty(target.parent)
            if exc.errno in (28, 122):
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise StorageError("ARTIFACT_INVALID", "An artifact could not be stored") from None
        else:
            os.close(descriptor)
        if written != expected_bytes:
            _unlink(temp)
            _rmdir_if_empty(target.parent)
            raise StorageError("ARTIFACT_INVALID", "An artifact changed while being copied")
        return key, target, temp, written, digest.hexdigest()

    def _finalise_temp(
        self,
        temp: Path,
        target: Path,
        *,
        reservation: _Reservation | None = None,
        size: int = 0,
    ) -> None:
        self._require_ownership()
        if reservation is not None:
            # Settle the reservation and rename under the ledger lock so a
            # capacity reading can never see the reserved temp and the settled
            # file at once (S05).
            try:
                self._settle_rename(reservation, int(size), temp, target)
            except BaseException:
                _unlink(temp)
                _unlink(target)
                _rmdir_if_empty(target.parent)
                raise
            return
        try:
            os.replace(temp, target)
        except OSError as exc:
            _unlink(temp)
            _unlink(target)
            _rmdir_if_empty(target.parent)
            if exc.errno in (28, 122):
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise StorageError("ARTIFACT_INVALID", "An artifact could not be stored") from None
        try:
            _fsync_dir(target.parent)
        except OSError as exc:
            # A successful rename followed by a failed directory fsync leaves an
            # unregistered target.  Remove it so recovery never has to guess.
            _unlink(target)
            _rmdir_if_empty(target.parent)
            if exc.errno in (28, 122):
                raise StorageError("DISK_FULL", "The data filesystem is full") from None
            raise StorageError("ARTIFACT_INVALID", "An artifact could not be stored") from None

    def _place_fd(
        self,
        source_fd: int,
        expected_bytes: int,
        reservation: _Reservation | None = None,
    ) -> StoredObject:
        key, target, temp, written, sha256 = self._copy_fd_to_temp(
            source_fd, expected_bytes, reservation
        )
        try:
            self._finalise_temp(temp, target, reservation=reservation, size=written)
        except BaseException:
            _unlink(temp)
            raise
        return StoredObject(key=key, path=target, bytes=written, sha256=sha256)

    def _place_file(
        self,
        source: Path,
        expected_bytes: int,
        reservation: _Reservation | None = None,
    ) -> StoredObject:
        descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            return self._place_fd(descriptor, expected_bytes, reservation)
        finally:
            os.close(descriptor)

    def put_bytes(self, data: bytes) -> StoredObject:
        """Store already-validated bytes (used by asset import)."""
        if not data:
            raise StorageError("ARTIFACT_INVALID", "The uploaded file is empty")
        self._require_ownership()
        with self._new_reservation(len(data)) as reservation:
            key = str(uuid.uuid4())
            target = self.object_path(key)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temp = target.parent / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
            digest = hashlib.sha256(data).hexdigest()
            descriptor = os.open(
                temp,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            try:
                _write_all(descriptor, data)
                os.fsync(descriptor)
            except OSError as exc:
                os.close(descriptor)
                _unlink(temp)
                _rmdir_if_empty(target.parent)
                if exc.errno in (28, 122):
                    raise StorageError("DISK_FULL", "The data filesystem is full") from None
                raise StorageError("INTERNAL", "The file could not be stored") from None
            else:
                os.close(descriptor)
            try:
                self._finalise_temp(temp, target, reservation=reservation, size=len(data))
            except BaseException:
                _unlink(temp)
                raise
            return StoredObject(key=key, path=target, bytes=len(data), sha256=digest)

    def put_file(self, source: Path) -> StoredObject:
        """Copy a Core-owned upload file into the object store."""
        try:
            info = os.stat(source)
        except OSError:
            raise StorageError("ARTIFACT_INVALID", "The uploaded file is missing") from None
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise StorageError("ARTIFACT_INVALID", "The uploaded file is empty")
        with self._new_reservation(int(info.st_size)) as reservation:
            return self._place_file(source, int(info.st_size), reservation)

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
        opened: list[tuple[ArtifactCandidate, int, int]] = []
        total = 0
        try:
            for candidate in candidates:
                relative = str(candidate.relative_path)
                if relative in seen:
                    raise StorageError("ARTIFACT_INVALID", "An artifact path was reused")
                seen.add(relative)
                descriptor, info = self._open_stable(staging, relative)
                opened.append((candidate, descriptor, int(info.st_size)))
                total += int(info.st_size)
                if total > self.limits.max_job_bytes:
                    raise StorageError("ARTIFACT_INVALID", "The job output is too large")
            # One reservation covers every object before a single byte is
            # copied, so concurrent writers cannot pass the same quota check.
            with self._new_reservation(total) as reservation:
                collected: list[CollectedArtifact] = []
                try:
                    for candidate, descriptor, size in opened:
                        key, target, temp, written, sha256 = self._copy_fd_to_temp(
                            descriptor, size, reservation
                        )
                        try:
                            after = os.fstat(descriptor)
                            if after.st_size != size or after.st_nlink != 1:
                                raise StorageError(
                                    "ARTIFACT_INVALID", "An artifact changed while being copied"
                                )
                            try:
                                format_name, media_type = media.detect_path(temp)
                            except media.UnsupportedMedia:
                                raise StorageError(
                                    "ARTIFACT_INVALID", "The artifact format is not supported"
                                ) from None
                            if str(candidate.format) != format_name:
                                raise StorageError(
                                    "ARTIFACT_INVALID",
                                    "The artifact format does not match its bytes",
                                )
                            if str(candidate.media_type) != media_type:
                                raise StorageError(
                                    "ARTIFACT_INVALID",
                                    "The artifact media type does not match its bytes",
                                )
                            try:
                                metadata = media.inspect_path(format_name, temp, written)
                            except (media.InvalidMedia, media.UnsupportedMedia):
                                raise StorageError(
                                    "ARTIFACT_INVALID", "The artifact bytes are not valid"
                                ) from None
                            # Core-owned inspection values come only from the
                            # validated copy.  Adapter keys that collide are
                            # rejected (dropped), never merged over the derived
                            # values; non-colliding extras are retained.
                            for key_name, value in candidate.metadata.items():
                                if str(key_name) not in media.CORE_METADATA_KEYS:
                                    metadata[str(key_name)] = value
                            self._finalise_temp(
                                temp, target, reservation=reservation, size=written
                            )
                        except BaseException:
                            _unlink(temp)
                            _unlink(target)
                            _rmdir_if_empty(target.parent)
                            raise
                        collected.append(
                            CollectedArtifact(
                                key=key,
                                relative_path=str(candidate.relative_path),
                                path=target,
                                bytes=written,
                                sha256=sha256,
                                format=format_name,
                                media_type=media_type,
                                role=str(candidate.role),
                                preview_kind=candidate.preview_kind,
                                parents=tuple(str(parent) for parent in candidate.parent_paths),
                                metadata=metadata,
                            )
                        )
                except BaseException:
                    self.discard(collected)
                    raise
        finally:
            for _, descriptor, _ in opened:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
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

    # -- private worker inputs -----------------------------------------
    @contextmanager
    def _input_reservation(self, fence: str) -> Iterator[_Reservation]:
        """The per-fence reservation held for the duration of one copy pass."""
        with self._lock:
            reservation = self._staging_reservations.get(fence)
            if reservation is None:
                reservation = _Reservation(self)
                self._staging_reservations[fence] = reservation
        try:
            yield reservation
        finally:
            # Every copy either settled under its final name or was unlinked,
            # so the pass never keeps capacity past its own lifetime.
            self._release_staging(fence)

    def private_inputs(self, fence: str, inputs: Mapping[str, Path]) -> dict[str, Path]:
        """Copy originals into a private, read-only per-job input directory."""
        self._require_ownership()
        with self.staging_write_scope(fence):
            self._require_ownership()
            # private input copies share the same exclusion boundary as
            # write_artifact: once a native reservation owns the fence, adding
            # bytes to its hidden staging tree would escape the capacity ledger.
            self._require_staging_write_allowed(fence)
            base = self.staging_path(fence) / "inputs"
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            opened: list[tuple[str, int, int]] = []
            total = 0
            try:
                for asset_id, source in inputs.items():
                    if not KEY_PATTERN.fullmatch(str(asset_id)):
                        raise StorageError("ARTIFACT_INVALID", "An input asset is not valid")
                    descriptor = os.open(
                        source,
                        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    )
                    try:
                        info = os.fstat(descriptor)
                    except BaseException:
                        os.close(descriptor)
                        raise
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        os.close(descriptor)
                        raise StorageError("ARTIFACT_INVALID", "An input asset is not valid")
                    opened.append((str(asset_id), descriptor, int(info.st_size)))
                    total += int(info.st_size)
                with self._input_reservation(fence) as reservation:
                    # Reserve every copy before the first byte is written.  The
                    # copy keeps its reservation under the temp name and is
                    # settled only once it appears as ``inputs/<asset>``.
                    reservation.ensure(total)
                    copies: dict[str, Path] = {}
                    for asset_id, descriptor, size in opened:
                        target = base / asset_id
                        temp = base / f"{TEMP_PREFIX}{uuid.uuid4().hex}"
                        writer = os.open(
                            temp,
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
                            0o400,
                        )
                        try:
                            os.lseek(descriptor, 0, os.SEEK_SET)
                            while chunk := os.read(descriptor, CHUNK_BYTES):
                                _write_all(writer, chunk)
                            os.fsync(writer)
                        except BaseException:
                            _unlink(temp)
                            raise
                        finally:
                            os.close(writer)
                        try:
                            self._settle_rename(reservation, size, temp, target)
                        except BaseException:
                            _unlink(temp)
                            raise
                        copies[asset_id] = target
                    _fsync_dir(base)
                    return copies
            finally:
                for _, descriptor, _ in opened:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    def cleanup_inputs(self, fence: str) -> None:
        if not FENCE_PATTERN.match(fence):
            return
        _force_rmtree(self.staging_path(fence) / "inputs")
        self._release_staging(fence)

    # -- delivery and reclamation --------------------------------------
    def open_object(
        self,
        key: str,
        *,
        expected_bytes: int | None = None,
        expected_sha256: str | None = None,
        format_name: str | None = None,
    ) -> int:
        """Open, validate and pin an object, returning a tracked descriptor."""
        path = self.object_path(key)
        with self._reclamation_guard() as owned:
            if not owned:
                raise StorageError("INTERNAL", "The data store is no longer owned")
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                raise StorageError("ARTIFACT_MISSING", "The object is missing") from None
            except OSError:
                raise StorageError("ARTIFACT_INVALID", "The object is unavailable") from None
            with self._lock:
                self._readers[key] = self._readers.get(key, 0) + 1
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StorageError("ARTIFACT_INVALID", "The object is not valid")
            if expected_bytes is not None and int(info.st_size) != int(expected_bytes):
                raise StorageError("ARTIFACT_INVALID", "The object length does not match")
            digest = hashlib.sha256()
            os.lseek(descriptor, 0, os.SEEK_SET)
            while chunk := os.read(descriptor, CHUNK_BYTES):
                digest.update(chunk)
            if expected_sha256 is not None and digest.hexdigest() != expected_sha256:
                raise StorageError("ARTIFACT_INVALID", "The object content does not match")
            if format_name is not None:
                duplicate = os.dup(descriptor)
                try:
                    with os.fdopen(duplicate, "rb") as handle:
                        media.inspect_stream(format_name, handle, int(info.st_size))
                except (media.InvalidMedia, media.UnsupportedMedia):
                    raise StorageError("ARTIFACT_INVALID", "The object bytes are not valid") from None
            os.lseek(descriptor, 0, os.SEEK_SET)
        except BaseException:
            self.release_object(key, descriptor)
            raise
        return descriptor

    def release_object(self, key: str, descriptor: int) -> None:
        try:
            os.close(descriptor)
        except OSError:
            pass
        with self._lock:
            remaining = self._readers.get(key, 0) - 1
            if remaining > 0:
                self._readers[key] = remaining
                return
            self._readers.pop(key, None)
            pending = key in self._pending
        if pending:
            with self._reclamation_guard() as owned:
                if owned:
                    self._reclaim_now(key)

    def reclaim(self, key: str) -> None:
        """Record a tombstoned object and unlink it when no reader is active."""
        with self._reclamation_guard() as owned:
            if owned:
                self._mark_for_reclamation(key)

    def _reclamation_guard(self):
        if self.ownership is None:
            return contextlib.nullcontext(True)
        return self.ownership.reclamation()

    def _mark_for_reclamation(self, key: str) -> None:
        try:
            self.object_path(key)
        except StorageError:
            return
        try:
            self.pending_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError:
            pass
        marker = self.pending_dir / key
        try:
            descriptor = os.open(
                marker,
                os.O_CREAT | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            os.close(descriptor)
        except OSError:
            pass
        with self._lock:
            active = self._readers.get(key, 0) > 0
            if active:
                self._pending.add(key)
                return
        self._reclaim_now(key)

    def _reclaim_now(self, key: str) -> None:
        path = self.object_path(key)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            with self._lock:
                self._pending.add(key)
            return
        _unlink(self.pending_dir / key)
        with self._lock:
            self._pending.discard(key)
        _rmdir_if_empty(path.parent)

    # -- recovery -------------------------------------------------------
    def recover_orphans(self, known_keys: Iterable[str]) -> dict[str, int]:
        known = set(known_keys)
        self._reset_reservations()
        self.quarantine_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.pending_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        summary = {
            "scanned": 0,
            "kept": 0,
            "quarantined": 0,
            "reclaimed": 0,
            "quarantine_removed": 0,
            "incoming_removed": self.cleanup_incoming(),
        }
        if self.pending_dir.exists():
            for entry in list(self.pending_dir.iterdir()):
                if not entry.is_file():
                    continue
                key = entry.name
                if not KEY_PATTERN.fullmatch(key):
                    _unlink(entry)
                    continue
                self.reclaim(key)
                summary["reclaimed"] += 1
        if not self.objects_dir.exists():
            summary["quarantine_removed"] = self._enforce_quarantine()
            return summary
        for directory, dirnames, files in os.walk(self.objects_dir):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
            if Path(directory) == self.incoming_dir:
                # Intake temps are handled by cleanup_incoming (and retained
                # for an in-process retry when unlink fails); never quarantine
                # a known upload temp as a generic orphan.
                dirnames[:] = []
                continue
            for name in files:
                scanned_name = name
                summary["scanned"] += 1
                if not scanned_name.startswith(TEMP_PREFIX) and scanned_name in known:
                    summary["kept"] += 1
                    continue
                source = Path(directory) / scanned_name
                target = self.quarantine_dir / scanned_name
                if target.exists():
                    target = self.quarantine_dir / f"{scanned_name}.{uuid.uuid4().hex[:8]}"
                try:
                    os.replace(source, target)
                    summary["quarantined"] += 1
                except OSError:
                    continue
        summary["quarantine_removed"] = self._enforce_quarantine()
        return summary

    def _enforce_quarantine(self) -> int:
        if not self.quarantine_dir.exists():
            return 0
        entries: list[tuple[float, int, Path]] = []
        total = 0
        now = time.time()
        for entry in self.quarantine_dir.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            try:
                info = entry.stat()
            except OSError:
                continue
            entries.append((info.st_mtime, int(info.st_size), entry))
            total += int(info.st_size)
        entries.sort(key=lambda item: item[0])
        removed = 0
        for modified, size, entry in entries:
            too_old = (
                self.quarantine_max_age_seconds > 0
                and now - modified > self.quarantine_max_age_seconds
            )
            too_large = total > self.quarantine_max_bytes
            if not too_old and not too_large:
                continue
            _unlink(entry)
            total -= size
            removed += 1
        return removed

    # -- delivery -------------------------------------------------------
    @staticmethod
    def read_range(path: Path, range_header: str | None) -> RangeResult:
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            raise StorageError("INTERNAL", "The object is unavailable") from None
        try:
            return ObjectStore.read_range_fd(descriptor, range_header)
        finally:
            os.close(descriptor)

    @staticmethod
    def read_range_fd(descriptor: int, range_header: str | None) -> RangeResult:
        try:
            total = int(os.fstat(descriptor).st_size)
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


def _close_fd(descriptor: int) -> None:
    try:
        os.close(descriptor)
    except OSError:
        return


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
