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
from pathlib import Path

LOCK_NAME = "studio.lock"
DIRECTORY_MODE = 0o700
FILE_MODE = 0o600


class StoreLocked(RuntimeError):
    """Another process already owns this data root."""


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
