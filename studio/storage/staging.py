"""Process-local staging write gates (T02) and the native worker boundary (U02).

An adapter may only create ordinary files below the per-fence staging directory
that Core handed it.  The staging tree is part of the durable store, so bytes an
adapter writes there are charged against ``limits.store_bytes`` by
:meth:`ObjectStore.usage` as soon as they exist.  That is too late: a worker can
write a whole output before Core notices the budget is exceeded.

:meth:`ObjectStore.new_staging` therefore registers a *gate* for the resolved
staging directory.  ``studio.backends.paths.write_artifact`` wraps its file
write in :func:`staging_write`, which asks the gate to reserve the bytes against
the shared ledger *before* the write starts.  The gate raises
:class:`studio.storage.objects.StorageError` ``DISK_FULL`` when the output would
not fit, so the adapter never creates an over-budget file.

A native child process cannot call :func:`staging_write`, so the same gate
exposes :meth:`StagingSpawn.spawn`.  ``studio.backends.paths.spawn_worker`` is
the supported boundary for a native worker.  The child never writes into
``plan.staging``: the gate makes that tree read-only (inputs stay readable) and
gives the child one write descriptor for framed artifact messages.  The whole
fence quota is reserved in the shared ledger before the child starts, so
``usage() + reserved_bytes`` accounts for the worker's possible output at every
instant.

Native output protocol (version ``1``)
--------------------------------------

The child receives the descriptor number in ``CREATION_WORKER_OUTPUT_FD`` and
``CREATION_WORKER_OUTPUT_PROTOCOL=1`` in its environment.  It sends one frame
per artifact on that descriptor::

    uint32  header length H      big-endian, 1..65536
    bytes   header               UTF-8 JSON object:
                                 {"path": "<relative POSIX path>", "size": N}
    bytes   payload              exactly N bytes

``path`` is relative to ``plan.staging``; absolute paths, ``..``, empty parts,
backslashes, NULs, duplicate paths, paths below ``inputs/`` and Core temporary
names are rejected.  ``N`` is the payload length.  Core checks the aggregate
``sum(N)`` against the fence quota *before* reading a payload.  A frame that
would cross the quota is rejected with
:class:`studio.contracts.runtime.RuntimeFault` ``DISK_FULL``; Core kills the
whole process group and publishes nothing.  A malformed frame is
``ARTIFACT_INVALID``.

Core writes accepted payloads into a private output area (not part of
``usage()``; the fence reservation covers it).  Only after the leader and every
remaining member of its process group/session are gone does Core move the
accepted files into ``plan.staging`` under their relative paths, restore the
staging permissions, and settle the reservation.  A child that tries to create
a file in ``plan.staging`` directly is denied by the read-only tree before a
byte is written.  A worker that starts a process without going through
:func:`spawn_worker` is still charged by ``usage()`` after the fact (and
rejected at collection), but it is not stopped while it runs.

One native worker may own a fence at a time, and it is exclusive with
:func:`staging_write`: while the worker's quota hides the fence from
``usage()``, an in-process gated write to the same fence is refused instead of
being settled into a tree the ledger cannot see.  Write sidecars before or
after the worker, not while it runs.

The registry is process-local and keyed by the resolved directory, so two
``ObjectStore`` instances that share a root do not share reservations (the
store ledger itself is per process).  When no gate is registered -- a fake
adapter, a unit test with a bare temporary directory, or a runtime that builds
its own staging tree -- :func:`staging_write` is a no-op and the caller writes
directly to the target, and :func:`spawn_worker` delegates to
``asyncio.create_subprocess_exec`` unchanged.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Iterator, Protocol

#: Environment variable holding the child's write descriptor number.
NATIVE_OUTPUT_FD_ENV = "CREATION_WORKER_OUTPUT_FD"
#: Environment variable holding the framed output protocol version.
NATIVE_OUTPUT_PROTOCOL_ENV = "CREATION_WORKER_OUTPUT_PROTOCOL"
#: The only framed output protocol version Core accepts.
NATIVE_OUTPUT_PROTOCOL_VERSION = "1"
#: Largest accepted frame header (JSON).  A frame header is tiny in practice.
NATIVE_OUTPUT_HEADER_MAX = 64 * 1024

__all__ = [
    "NATIVE_OUTPUT_FD_ENV",
    "NATIVE_OUTPUT_HEADER_MAX",
    "NATIVE_OUTPUT_PROTOCOL_ENV",
    "NATIVE_OUTPUT_PROTOCOL_VERSION",
    "StagingGate",
    "StagingSpawn",
    "StagingWrite",
    "register_staging_limit",
    "staging_limit",
    "staging_write",
    "unregister_staging_limit",
    "unregister_staging_tree",
]


class StagingWrite(Protocol):
    """The handle yielded by a gated :func:`staging_write`.

    ``path`` is a private temporary file inside the staging tree that
    :meth:`ObjectStore.usage` does not count.  The caller writes the artifact
    bytes there and then calls :meth:`commit` with the final target; the gate
    settles the reservation and renames the temporary into place as one step
    under the ledger lock.  A caller that raises before ``commit`` leaves no
    bytes and no reservation behind.
    """

    path: Path

    def commit(self, target: Path) -> None: ...


class StagingSpawn(Protocol):
    """The native-worker half of a staging gate.

    ``spawn`` reserves the worker's output quota, makes the staging tree
    read-only for the child, starts ``argv`` as a new session/process group,
    and passes one write descriptor for framed artifact messages (see the
    module docstring).  The returned wrapper's ``wait``/``communicate`` reap
    the whole group, move accepted files into staging and settle the
    reservation; they raise
    :class:`studio.contracts.runtime.RuntimeFault` ``DISK_FULL`` when a frame
    would cross the quota.  Only one native worker may run per staging fence at
    a time.
    """

    async def spawn(self, argv: Sequence[str], **kwargs: object) -> object: ...


class StagingGate(Protocol):
    """A per-staging-directory write gate owned by one :class:`ObjectStore`."""

    def write(self, size: int) -> AbstractContextManager[StagingWrite]:
        """Return a context manager yielding a :class:`StagingWrite`."""

    def close(self) -> None: ...


_registry_lock = threading.Lock()
_gates: dict[Path, StagingGate] = {}


def _key(path: Path) -> Path:
    return Path(path).resolve()


def register_staging_limit(path: Path, gate: StagingGate) -> None:
    """Register ``gate`` for the resolved staging directory ``path``."""
    with _registry_lock:
        _gates[_key(path)] = gate


def unregister_staging_limit(path: Path) -> None:
    """Forget the gate for ``path``; a missing entry is not an error."""
    with _registry_lock:
        _gates.pop(_key(path), None)


def unregister_staging_tree(root: Path) -> None:
    """Forget every gate at or below ``root`` (staging-wide cleanup/restart)."""
    base = _key(root)
    with _registry_lock:
        for key in [key for key in _gates if key == base or base in key.parents]:
            _gates.pop(key, None)


def staging_limit(path: Path) -> StagingGate | None:
    """Return the gate registered for ``path``, if any."""
    with _registry_lock:
        return _gates.get(_key(path))


@contextmanager
def staging_write(path: Path, size: int) -> Iterator[StagingWrite | None]:
    """Reserve ``size`` bytes before the caller writes below ``path``.

    Yields ``None`` when no gate is registered (a no-op write).  Otherwise the
    gate checks ``usage() + reserved_bytes + size`` against the configured
    budget while holding the store ledger lock, reserves the bytes, and yields a
    :class:`StagingWrite` whose ``path`` the caller must write and ``commit``.
    Overflow raises ``StorageError("DISK_FULL", ...)`` before any byte exists.
    """
    gate = staging_limit(path)
    if gate is None:
        yield None
        return
    with gate.write(int(size)) as pending:
        yield pending
