"""Process-lifetime exclusion for one data root.

The lock is an exclusive, non-blocking ``flock`` on ``<data_dir>/studio.lock``.
It is taken before migrations, the database, the object layout or recovery run,
and held for as long as the :class:`~studio.core.container.Container` lives.
A second Core that opens the same data root therefore never touches the store;
it fails startup with :class:`StoreLocked` instead.
"""

from __future__ import annotations

import errno
import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

LOCK_NAME = "studio.lock"
DIRECTORY_MODE = 0o700
FILE_MODE = 0o600


class StoreLocked(RuntimeError):
    """Another process already owns this data root."""


class StoreOwnershipLost(RuntimeError):
    """A writer resumed after this Core released the data root.

    ``asyncio.to_thread`` cannot be cancelled: a cancelled task leaves its OS
    thread running.  A SQLite publication or a placement copy that resumes
    after the hand-off must therefore abort instead of mutating the next
    owner's store.  The message never carries a host path.
    """


def ensure_private_directory(path: Path) -> None:
    """Create ``path`` and force ``0700`` without relying on the umask."""
    Path(path).mkdir(parents=True, exist_ok=True)
    os.chmod(path, DIRECTORY_MODE)


class StoreLock:
    """Exclusive lifetime lock for a single data root."""

    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / LOCK_NAME
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        ensure_private_directory(self.path.parent)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(self.path, flags, FILE_MODE)
        try:
            os.fchmod(descriptor, FILE_MODE)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(descriptor)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                # Never include the host path in the exception or the log.
                raise StoreLocked("the data store is already in use") from None
            raise
        self._fd = descriptor

    def release(self) -> None:
        descriptor, self._fd = self._fd, None
        if descriptor is None:
            return
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def __enter__(self) -> StoreLock:
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


class StoreOwnership:
    """Process-wide flag for the data-root ownership period.

    The flag is activated only after the ``flock`` is held and deactivated
    *before* it is released.  Every store-mutating boundary (the guarded
    database transaction and, from W2, the object store's placement and staging
    gates) calls :meth:`require`, so a worker thread that outlives the
    shutdown cannot commit after the next owner acquired the root.

    Reclamation holds the ownership guard for its filesystem changes.
    Deactivation waits for that guarded I/O before the caller releases flock.
    """

    def __init__(self) -> None:
        self._owned = False
        self._guard = Lock()

    @property
    def owned(self) -> bool:
        """True while this Core holds the data-root lock."""

        return self._owned

    def activate(self) -> None:
        """Mark the ownership period as open (called after ``flock``)."""

        with self._guard:
            self._owned = True

    def deactivate(self) -> None:
        """Close the ownership period (called before ``LOCK_UN``)."""

        with self._guard:
            self._owned = False

    @contextmanager
    def reclamation(self) -> Iterator[bool]:
        """Keep ownership stable across a physical reclamation."""
        with self._guard:
            yield self._owned

    def require(self) -> None:
        """Raise :class:`StoreOwnershipLost` unless the root is still owned."""

        if not self._owned:
            raise StoreOwnershipLost("the data store is no longer owned")
