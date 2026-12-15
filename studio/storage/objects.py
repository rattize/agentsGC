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
import hashlib
import json
import os
import re
import select
import shutil
import signal
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator, Mapping, Sequence

from studio.contracts.runtime import ArtifactCandidate, RuntimeFault
from studio.core import media
from studio.core.config import LimitsSettings
from studio.storage.staging import (
    NATIVE_OUTPUT_FD_ENV,
    NATIVE_OUTPUT_HEADER_MAX,
    NATIVE_OUTPUT_PROTOCOL_ENV,
    NATIVE_OUTPUT_PROTOCOL_VERSION,
    register_staging_limit,
    unregister_staging_limit,
    unregister_staging_tree,
)

CHUNK_BYTES = 1024 * 1024
TEMP_PREFIX = ".tmp-"
FENCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KEY_PATTERN = re.compile(r"^[0-9a-f-]{36}$")
PENDING_DIR = ".pending"
INCOMING_DIR = "incoming"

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


def _fsize_limiter(quota: int) -> Callable[[], None]:
    """Return a ``preexec_fn`` that bounds every child file to ``quota`` bytes."""

    def limit() -> None:
        try:
            import resource
        except ImportError:  # pragma: no cover - non-POSIX
            return
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (quota, quota))
            # The default SIGXFSZ action can dump core into the staging tree.
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (OSError, ValueError):  # pragma: no cover - defensive
            return

    return limit


async def _spawn_limited(
    argv: Sequence[str],
    quota: int,
    options: Mapping[str, object],
    *,
    env: Mapping[str, str] | None = None,
    pass_fds: Sequence[int] = (),
) -> asyncio.subprocess.Process:
    """Start ``argv`` in its own session with a file-size limit of ``quota``.

    ``pass_fds`` keeps the Core-owned output descriptor open in the child and
    ``env`` carries its number (and the protocol version) to the child.
    """
    args = [
        item if isinstance(item, (str, bytes)) else os.fspath(item)  # type: ignore[arg-type]
        for item in argv
    ]
    kwargs = dict(options)
    if "preexec_fn" in kwargs:
        raise ValueError("spawn_worker owns the child's resource limits")
    kwargs["start_new_session"] = True
    if env is not None:
        kwargs["env"] = dict(env)
    if os.name == "posix":
        inherited = tuple(kwargs.pop("pass_fds", ())) + tuple(pass_fds)
        if inherited:
            kwargs["pass_fds"] = tuple(dict.fromkeys(inherited))
            kwargs["close_fds"] = True
        kwargs["preexec_fn"] = _fsize_limiter(quota)
    return await asyncio.create_subprocess_exec(*args, **kwargs)


class _ProtocolError(Exception):
    """A native worker sent bytes that do not match the framed protocol."""


class _Aborted(Exception):
    """The output reader was told to stop (cancellation or cleanup)."""


def _group_alive(pgid: int) -> bool:
    """Whether the process group ``pgid`` still has at least one member."""
    if not hasattr(os, "killpg"):  # pragma: no cover - non-POSIX
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _group_has_live_members(
    pgid: int, *, session_must_match: bool = False
) -> bool | None:
    """Whether ``pgid`` still has a non-zombie member.

    ``killpg(pgid, 0)`` keeps succeeding while the reaped leader is still a
    zombie (for example while the asyncio child watcher is about to collect
    it).  The synchronous cleanup path cannot reap the leader without racing
    that watcher, so it uses ``/proc`` to distinguish a live descendant from
    the leader's zombie.  ``None`` means ``/proc`` is unavailable.

    With ``session_must_match`` the scan only counts a member whose session
    equals the group id.  ``spawn_worker`` always starts the child with
    ``start_new_session``, so this rejects a recycled group id owned by an
    unrelated process before Core sends it a signal.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:  # pragma: no cover - non-Linux
        return None
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                stat_line = handle.read()
        except OSError:
            continue
        # The command name may contain spaces and parentheses; fields after the
        # final ')' are state, ppid, pgrp, session, ...
        try:
            tail = stat_line.rsplit(b")", 1)[1].split()
            state = tail[0]
            pgrp = int(tail[2])
            session = int(tail[3])
        except (IndexError, ValueError):
            continue
        if pgrp != pgid or state == b"Z":
            continue
        if session_must_match and session != pgid:
            continue
        return True
    return False


def _force_rmtree(path: Path) -> None:
    """Remove ``path`` even when a native fence left its directories read-only."""
    root = Path(path)
    if not root.exists() and not root.is_symlink():
        return
    for directory, _dirnames, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            _chmod(Path(directory) / name, 0o600)
        _chmod(Path(directory), 0o700)
    _chmod(root, 0o700)
    shutil.rmtree(root, ignore_errors=True)


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode, follow_symlinks=False)
    except (OSError, NotImplementedError):
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _tree_paths(root: Path) -> list[Path]:
    """Every regular file/directory below ``root`` without following links."""
    paths: list[Path] = []
    stack = [Path(root)]
    while stack:
        current = stack.pop()
        paths.append(current)
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    paths.append(Path(entry.path))
            except OSError:
                continue
    return paths


def _make_tree_readonly(root: Path) -> list[tuple[Path, int]]:
    """Remove write permission from ``root`` and return the original modes."""
    saved: list[tuple[Path, int]] = []
    try:
        for path in _tree_paths(root):
            try:
                mode = stat.S_IMODE(os.lstat(path).st_mode)
            except OSError:
                continue
            saved.append((path, mode))
            _chmod(path, mode & ~0o222)
    except BaseException:
        _restore_tree_modes(saved)
        raise
    return saved


def _restore_tree_modes(saved: Sequence[tuple[Path, int]]) -> None:
    for path, mode in reversed(saved):
        _chmod(path, mode)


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
        "_reader",
        "_read_fd",
        "_output_dir",
        "_accepted",
        "_accepted_paths",
        "_accepted_total",
        "_stop_reader",
        "_reader_failure",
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
        self._reader: asyncio.Task[None] | None = None
        self._read_fd: int | None = int(read_fd)
        self._output_dir = Path(output_dir)
        self._accepted: list[tuple[str, Path, int]] = []
        self._accepted_paths: set[str] = set()
        self._accepted_total = 0
        self._stop_reader = threading.Event()
        self._reader_failure: RuntimeFault | None = None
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
            except OSError:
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

    async def _read_output(self) -> None:
        try:
            await asyncio.to_thread(self._consume_frames)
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
                "DISK_FULL" if exc.errno in (28, 122) else "INTERNAL",
                "The configured storage is full"
                if exc.errno in (28, 122)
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

    async def _finish_reader(self) -> None:
        reader = self._reader
        self._reader = None
        if reader is not None:
            try:
                await asyncio.wait_for(reader, NATIVE_REAP_TIMEOUT)
            except BaseException:
                self._stop_reader.set()
                self._kill_group()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(reader, NATIVE_REAP_TIMEOUT)
        self._close_read_fd()

    # -- process group ownership ---------------------------------------
    async def _monitor_loop(self) -> None:
        """Kill the group if the child writes into the read-only tree."""
        while True:
            await asyncio.sleep(NATIVE_MONITOR_INTERVAL)
            if (
                self._store._native_reservations.get(self._fence)
                is not self._reservation
            ):
                # Cleanup or a restart released the fence: stop watching.
                return
            # The protocol writes only to Core's output area, never staging.
            # Any growth here is a direct write that bypassed the boundary.
            if self._store._tree_bytes(self._root) > self._baseline:
                self._killed = True
                self._kill_group()
                return

    def _kill_group(self) -> None:
        self._store._signal_native_group(self._process)

    async def _stop_monitor(self) -> None:
        monitor = self._monitor
        self._monitor = None
        if monitor is None:
            return
        monitor.cancel()
        with contextlib.suppress(BaseException):
            await monitor

    async def _reap_group(self) -> None:
        """Kill and wait for every remaining process-group member.

        The leader is reaped first so its zombie cannot keep ``killpg(pgid,
        0)`` alive while Core waits for the descendants to disappear.
        """
        pgid = self._process.pid
        if self._process.returncode is None:
            if _group_alive(pgid):
                self._kill_group()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._process.wait(), NATIVE_REAP_TIMEOUT)
        if not _group_alive(pgid):
            return
        self._kill_group()
        deadline = time.monotonic() + NATIVE_REAP_TIMEOUT
        while time.monotonic() < deadline:
            if not _group_alive(pgid):
                return
            await asyncio.sleep(0.01)

    def _move_output(self) -> None:
        """Move accepted files into staging after the group is gone."""
        for relative, source, _size in self._accepted:
            parts = self._store._parts(relative)
            target = self._root.joinpath(*parts)
            try:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if target.exists() or target.is_symlink():
                    raise StorageError(
                        "ARTIFACT_INVALID", "The worker output path was reused"
                    )
                os.replace(source, target)
            except StorageError:
                raise
            except OSError as exc:
                if exc.errno in (28, 122):
                    raise StorageError(
                        "DISK_FULL", "The data filesystem is full"
                    ) from None
                raise StorageError(
                    "ARTIFACT_INVALID", "The worker output could not be stored"
                ) from None
        directories = {
            self._root.joinpath(*self._store._parts(relative)[:-1])
            for relative, _source, _size in self._accepted
        }
        for directory in directories:
            try:
                _fsync_dir(directory)
            except OSError:
                pass
        self._store._remove_native_output(self._fence)

    async def _settle(self, *, abort: bool) -> RuntimeFault | None:
        """Reap the group, move accepted output and settle the ledger."""
        if self._settled:
            return self._failure
        await self._stop_monitor()
        if abort:
            self._stop_reader.set()
            self._killed = True
        await self._reap_group()
        await self._finish_reader()
        code = self._process.returncode
        growth = self._store._tree_bytes(self._root) - self._baseline
        failure = self._reader_failure
        over = self._killed or failure is not None or growth > 0
        if code is not None and code != 0 and growth >= self._quota:
            # The kernel file-size limit turned a bypass write into EFBIG.
            over = True
        if code is not None and code == -getattr(signal, "SIGXFSZ", 25):
            over = True
        if over or abort:
            self._store._restore_native_modes(self._fence)
            self._store._remove_native_output(self._fence)
            # Drop the worker's tree while it is still excluded from usage(),
            # so no capacity sample ever counts the over-budget bytes.
            _force_rmtree(self._root)
        else:
            try:
                self._store._restore_native_modes(self._fence)
                self._move_output()
            except StorageError as exc:
                failure = RuntimeFault(exc.code, exc.public_message)
                over = True
                self._store._remove_native_output(self._fence)
                _force_rmtree(self._root)
        self._store._close_native(self._fence, self._root, self._reservation)
        self._settled = True
        if abort:
            self._failure = None
        elif over:
            self._failure = failure or RuntimeFault(
                "DISK_FULL", "The configured storage is full"
            )
        else:
            self._failure = None
        return self._failure

    async def wait(self) -> int:
        """Wait for the worker, its whole group and its output to settle."""
        if self._settled:
            if self._failure is not None:
                raise self._failure
            code = self._process.returncode
            return 0 if code is None else int(code)
        try:
            code = await self._process.wait()
        except BaseException:
            await self._settle(abort=True)
            raise
        failure = await self._settle(abort=False)
        if failure is not None:
            raise failure
        return int(code)

    async def communicate(
        self, input: bytes | None = None
    ) -> tuple[bytes | None, bytes | None]:
        """Collect the worker's output and settle the reservation it held."""
        try:
            result = await self._process.communicate(input)
        except BaseException:
            await self._settle(abort=True)
            raise
        failure = await self._settle(abort=False)
        if failure is not None:
            raise failure
        return result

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
        store._require_ownership()
        if self._closed:
            raise StorageError("INTERNAL", "The staging area was released")
        if self.fence in store._native_reservations:
            # The native quota hides the whole fence from usage(); settling an
            # in-process write into that hidden tree would lose its bytes.
            # Writers serialise with the native worker instead.
            raise StorageError(
                "INTERNAL", "The staging area is reserved by a native worker"
            )
        size = int(size)
        if size < 0:
            raise StorageError("INTERNAL", "The write size is not valid")
        # The reservation is taken before the adapter creates any byte, and it
        # is the same ledger placement/upload writers use, so a concurrent
        # collection or import cannot pass the quota check first.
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
        reservation, quota, baseline = store._open_native(self.fence, self.root)
        read_fd: int | None = None
        write_fd: int | None = None
        output_dir: Path | None = None
        try:
            output_dir = store._begin_native_output(self.fence, self.root)
            read_fd, write_fd = os.pipe()
            provided_env = kwargs.get("env")
            base_env = dict(os.environ if provided_env is None else provided_env)  # type: ignore[arg-type]
            base_env[NATIVE_OUTPUT_FD_ENV] = str(write_fd)
            base_env[NATIVE_OUTPUT_PROTOCOL_ENV] = NATIVE_OUTPUT_PROTOCOL_VERSION
            process = await _spawn_limited(
                argv,
                quota,
                kwargs,
                env=base_env,
                pass_fds=(write_fd,),
            )
        except BaseException:
            # The child never ran (or could not be given the boundary): return
            # the ledger, the exclusion and any permission change.
            if read_fd is not None:
                _close_fd(read_fd)
            if write_fd is not None:
                _close_fd(write_fd)
            store._close_native(self.fence, self.root, reservation)
            raise
        finally:
            if write_fd is not None:
                # The parent keeps no write end: EOF is the child's exit.
                _close_fd(write_fd)
        assert read_fd is not None and output_dir is not None
        wrapper = _NativeProcess(
            store,
            self.fence,
            self.root,
            reservation,
            quota,
            baseline,
            process,
            read_fd,
            output_dir,
        )
        store._native_processes[self.fence] = wrapper
        wrapper._reader = asyncio.create_task(
            wrapper._read_output(), name=f"native-output-{self.fence}"
        )
        wrapper._monitor = asyncio.create_task(
            wrapper._monitor_loop(), name=f"native-budget-{self.fence}"
        )
        return wrapper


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
        self._lock = threading.Lock()
        #: Set by Core's lifecycle owner (``StoreOwnership``).  Absent/None in
        #: unit tests; when present, every store mutation calls ``require()`` so
        #: a writer that lost the store cannot touch staging or placement.
        self.ownership: object | None = None
        # Shared capacity ledger: bytes reserved for writes that are not on
        # disk yet, keyed by upload temp and by staging fence for the
        # reservations that must outlive a single call.
        self._reserved = 0
        self._upload_reservations: dict[Path, _Reservation] = {}
        self._staging_reservations: dict[str, _Reservation] = {}
        # Adapter-output gates, one per live staging fence.
        self._staging_gates: dict[str, _StoreStagingGate] = {}
        # Native workers started through the gate (U02): one reservation per
        # fence (the worker's whole output quota) and the staging directories
        # whose bytes usage() must not count while that quota is reserved.
        self._native_reservations: dict[str, _Reservation] = {}
        self._native_excluded: dict[Path, int] = {}
        self._native_processes: dict[str, _NativeProcess] = {}
        # Original staging permissions to restore once a native child is gone,
        # and the Core-owned output directory for each live fence.
        self._native_modes: dict[str, list[tuple[Path, int]]] = {}
        self._native_output: dict[str, Path] = {}
        # ``usage()`` reads the exclusion set without the ledger lock (it is
        # itself called under it), so the set has its own lock.  It is always
        # taken after ``_lock`` and never takes ``_lock``, so there is no cycle.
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
            reservation.release()
            raise
        with self._lock:
            self._upload_reservations[path] = reservation
        return path, descriptor

    def reserve_upload_bytes(self, path: Path, size: int) -> None:
        """Reserve room for the next body frame before it is written."""
        self._require_ownership()
        reservation = self._upload_reservation(path)
        if reservation is not None:
            reservation.ensure(size, step=UPLOAD_RESERVE_STEP)

    def commit_upload_bytes(self, path: Path, size: int) -> None:
        """Record that ``size`` reserved upload bytes are now on disk."""
        reservation = self._upload_reservation(path)
        if reservation is not None:
            reservation.materialise(size)

    def discard_upload(self, path: Path) -> None:
        _unlink(path)
        self._release_upload(path)

    def cleanup_incoming(self) -> int:
        if not self.incoming_dir.exists():
            return 0
        removed = 0
        for entry in self.incoming_dir.iterdir():
            if entry.is_file() and not entry.is_symlink():
                _unlink(entry)
                self._release_upload(entry)
                removed += 1
        return removed

    # -- capacity -------------------------------------------------------
    def usage(self) -> int:
        """Settled bytes the store holds: objects, intake, staging, quarantine.

        Placement temps (``objects/<xx>/.tmp-*``), adapter output still being
        written below a staging fence (a staging ``.tmp-*`` file) and private
        input copies still under a temp name are owned by a reservation until
        the rename settles them, so they are counted from the ledger instead.
        Counting them here as well would charge one byte twice, and counting a
        temp that is renamed mid-walk would lose it entirely.  Upload intake
        keeps its name for its whole life, so it is counted here, and every
        other worker-written byte in staging is charged as soon as it lands.

        A native worker's staging tree is hidden while its whole output quota
        is reserved (U02): ``reserved_bytes`` already carries that quota and
        the bytes the fence held before the spawn, so counting the child's
        bytes as well would charge them twice.
        """
        total = 0
        with self._native_lock:
            excluded = set(self._native_excluded)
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
                    try:
                        total += os.lstat(os.path.join(directory, name)).st_size
                    except OSError:
                        continue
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

        ``usage()`` walks the filesystem while ``reserved_bytes`` is the
        in-process ledger; reading them separately can straddle a rename.  This
        helper takes the ledger lock, so a capacity sampler sees exactly the
        charge the next writer would be checked against.
        """
        with self._lock:
            return self.usage() + self._reserved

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
        """Reserve ``extra`` more bytes atomically against ``usage()``."""
        extra = int(extra)
        with self._lock:
            if reservation._released:
                raise StorageError("INTERNAL", "A storage reservation was released")
            if extra <= 0:
                return True
            budget = self.limits.store_bytes - self.limits.reserve_bytes
            if self.usage() + self._reserved + extra > budget:
                if probe:
                    return False
                raise StorageError("DISK_FULL", "The configured storage is full")
            if free_bytes(self.root) < self._reserved + extra + self.limits.reserve_bytes:
                if probe:
                    return False
                raise StorageError("DISK_FULL", "The data filesystem is full")
            reservation._amount += extra
            self._reserved += extra
            return True

    def _materialise(self, reservation: _Reservation, size: int) -> None:
        with self._lock:
            if reservation._released:
                raise StorageError("INTERNAL", "A storage reservation was released")
            if size > reservation._amount:
                raise StorageError("INTERNAL", "A write exceeded its reservation")
            reservation._amount -= size
            self._reserved -= size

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

    def _release(self, reservation: _Reservation) -> None:
        with self._lock:
            if reservation._released:
                return
            reservation._released = True
            self._reserved -= reservation._amount
            reservation._amount = 0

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
            try:
                os.replace(temp, target)
            except OSError as exc:
                reservation._amount += size
                self._reserved += size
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
        with self._lock:
            reservation = self._upload_reservations.pop(Path(path), None)
        if reservation is not None:
            reservation.release()

    def _release_staging(self, fence: str) -> None:
        with self._lock:
            reservation = self._staging_reservations.pop(fence, None)
        if reservation is not None:
            reservation.release()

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
        """
        self._require_ownership()
        with self._lock:
            if fence in self._native_reservations:
                raise StorageError(
                    "INTERNAL",
                    "A native worker is already running for this staging area",
                )
            budget = self.limits.store_bytes - self.limits.reserve_bytes
            baseline = self._tree_bytes(root)
            quota = min(
                int(self.limits.max_job_bytes),
                budget - self.usage() - self._reserved,
            )
            if quota <= 0:
                raise StorageError("DISK_FULL", "The configured storage is full")
            amount = baseline + quota
            if free_bytes(self.root) < self._reserved + amount + self.limits.reserve_bytes:
                raise StorageError("DISK_FULL", "The data filesystem is full")
            reservation = _Reservation(self)
            reservation._amount = amount
            self._reserved += amount
            self._native_reservations[fence] = reservation
            key = Path(root).resolve()
            with self._native_lock:
                self._native_excluded[key] = self._native_excluded.get(key, 0) + 1
            return reservation, quota, baseline

    def _begin_native_output(self, fence: str, root: Path) -> Path:
        """Create the private output area and make the child's staging read-only.

        The output area is Core-owned (mode 0700) and outside the directories
        ``usage()`` walks.  The whole fence quota is already reserved, so its
        bytes are accounted for by the ledger.  The original staging modes are
        kept until the group is reaped so Core can restore them before moving
        the accepted files into place.
        """
        self.native_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        output = self.native_dir / fence
        _force_rmtree(output)
        output.mkdir(mode=0o700)
        try:
            saved = _make_tree_readonly(root)
        except BaseException:
            _force_rmtree(output)
            raise
        with self._lock:
            self._native_modes[fence] = saved
            self._native_output[fence] = output
        return output

    def _restore_native_modes(self, fence: str) -> None:
        with self._lock:
            saved = self._native_modes.pop(fence, None)
        if saved:
            _restore_tree_modes(saved)

    def _remove_native_output(self, fence: str) -> None:
        with self._lock:
            output = self._native_output.pop(fence, None)
        if output is not None:
            _force_rmtree(output)

    @staticmethod
    def _signal_native_group(process: asyncio.subprocess.Process) -> None:
        """Send SIGKILL to a native worker's process group if it still exists."""
        pgid = process.pid
        if not _group_alive(pgid):
            return
        # Our child started a new session, so a live member of the group also
        # has session == pgid.  Refuse to signal a recycled, unrelated group.
        if _group_has_live_members(pgid, session_must_match=True) is False:
            return
        if not hasattr(os, "killpg"):  # pragma: no cover - non-POSIX
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass
            return
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass
        except OSError:  # pragma: no cover - defensive
            pass

    @classmethod
    def _reap_native_group_sync(cls, process: asyncio.subprocess.Process) -> None:
        """Kill and wait for a group without reaping the leader ourselves.

        The synchronous cleanup path cannot call ``waitpid`` on the leader
        without racing asyncio's child watcher.  It therefore waits until no
        non-zombie group member remains.  The async ``wait`` path reaps the
        leader first and additionally waits for ``killpg(pgid, 0)`` to report
        ``ESRCH``.
        """
        pgid = process.pid
        if not _group_alive(pgid):
            return
        cls._signal_native_group(process)
        deadline = time.monotonic() + NATIVE_REAP_TIMEOUT
        while time.monotonic() < deadline:
            if not _group_alive(pgid):
                return
            live = _group_has_live_members(pgid, session_must_match=True)
            if live is False:
                return
            time.sleep(0.01)

    def _stop_native(self, fence: str) -> None:
        """Stop a fence's process group, restore modes and drop its output."""
        with self._lock:
            process = self._native_processes.pop(fence, None)
        if process is not None:
            process._stop_reader.set()
            self._reap_native_group_sync(process._process)
            process._close_read_fd()
        self._restore_native_modes(fence)
        self._remove_native_output(fence)

    def _stop_all_native(self) -> None:
        with self._lock:
            fences = set(self._native_processes)
            fences.update(self._native_modes)
            fences.update(self._native_output)
        for fence in fences:
            self._stop_native(fence)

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
                self._native_processes.pop(fence, None)
                key = Path(root).resolve()
                with self._native_lock:
                    remaining = self._native_excluded.get(key, 0) - 1
                    if remaining > 0:
                        self._native_excluded[key] = remaining
                    else:
                        self._native_excluded.pop(key, None)
            if not reservation._released:
                reservation._released = True
                self._reserved -= reservation._amount
                reservation._amount = 0

    def _release_native(self, fence: str) -> None:
        """Drop a fence's native reservation and exclusion (cleanup/restart)."""
        self._stop_native(fence)
        with self._lock:
            reservation = self._native_reservations.pop(fence, None)
            self._native_processes.pop(fence, None)
            key = Path(self.staging_dir / fence).resolve()
            with self._native_lock:
                self._native_excluded.pop(key, None)
            if reservation is not None and not reservation._released:
                reservation._released = True
                self._reserved -= reservation._amount
                reservation._amount = 0

    def _release_all_native(self) -> None:
        self._stop_all_native()
        with self._lock:
            reservations = list(self._native_reservations.values())
            self._native_reservations.clear()
            self._native_processes.clear()
            with self._native_lock:
                self._native_excluded.clear()
            for reservation in reservations:
                if not reservation._released:
                    reservation._released = True
                    self._reserved -= reservation._amount
                    reservation._amount = 0

    def _cleanup_native_dir(self) -> None:
        if not self.native_dir.exists():
            return
        for entry in self.native_dir.iterdir():
            _force_rmtree(entry)

    def _close_staging_gate(self, fence: str) -> None:
        gate = self._staging_gates.pop(fence, None)
        if gate is None:
            return
        gate.close()
        unregister_staging_limit(gate.root)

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
        for reservation in reservations:
            reservation.release()

    def _reset_reservations(self) -> None:
        """Drop in-process reservations; startup recovery owns the bytes."""
        self._close_all_staging_gates()
        with self._lock:
            reservations = list(self._upload_reservations.values())
            reservations.extend(self._staging_reservations.values())
            self._upload_reservations.clear()
            self._staging_reservations.clear()
        for reservation in reservations:
            reservation.release()
        self._release_all_native()
        self._cleanup_native_dir()

    # -- staging cleanup ------------------------------------------------
    def cleanup_staging(self, fence: str) -> None:
        if not FENCE_PATTERN.match(fence):
            return
        self._close_staging_gate(fence)
        # Stop the whole group before removing the tree or restoring the
        # permissions, so a descendant cannot recreate the fence afterwards.
        self._stop_native(fence)
        # Retire a gate another in-process owner registered for this fence.
        unregister_staging_limit(self.staging_dir / fence)
        _force_rmtree(self.staging_dir / fence)
        self._release_staging(fence)
        self._release_native(fence)

    def cleanup_all_staging(self) -> int:
        self._close_all_staging_gates()
        self._stop_all_native()
        self._cleanup_native_dir()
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
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
        except FileNotFoundError:
            raise StorageError("ARTIFACT_MISSING", "The object is missing") from None
        except OSError:
            raise StorageError("ARTIFACT_INVALID", "The object is unavailable") from None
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
            os.close(descriptor)
            raise
        with self._lock:
            self._readers[key] = self._readers.get(key, 0) + 1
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
            self._reclaim_now(key)

    def reclaim(self, key: str) -> None:
        """Record a tombstoned object and unlink it when no reader is active."""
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
                self._reclaim_now(key)
                summary["reclaimed"] += 1
        if not self.objects_dir.exists():
            summary["quarantine_removed"] = self._enforce_quarantine()
            return summary
        for directory, dirnames, files in os.walk(self.objects_dir):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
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
