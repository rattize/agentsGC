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
the supported boundary for a worker that must write below ``plan.staging``
directly: it asks the gate to reserve the worker's whole output quota, starts
the child with a file-size limit and its own process group, and watches the
staging tree while it runs.  The gate hides the native tree from ``usage()``
while the quota is reserved, so ``usage() + reserved_bytes`` accounts for the
worker exactly once.  A worker that starts a process without going through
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

__all__ = [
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

    ``spawn`` reserves the worker's output quota, starts ``argv`` as a new
    session/process group with ``RLIMIT_FSIZE`` set to that quota, and returns a
    process-like wrapper.  The wrapper's ``wait``/``communicate`` settle the
    reservation and raise
    :class:`studio.contracts.runtime.RuntimeFault` ``DISK_FULL`` when the child
    hit the quota.  Only one native worker may run per staging fence at a time.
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
