"""Host lock that proves this process owns the GPU.

``flock`` is used because it is released by the kernel when the process dies,
so a crashed Core never leaves a stale lock behind.  The lock is advisory: a
second Studio instance is refused, an unrelated desktop process is only observed
through NVML.
"""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path

from studio.contracts.runtime import RuntimeFault

CONFLICT_MESSAGE = "GPU is owned by another process"
UNAVAILABLE_MESSAGE = "GPU lock file could not be opened"


class HostLock:
    """Exclusive, non-blocking ``flock`` held for the lifetime of the process."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise RuntimeFault("INTERNAL", UNAVAILABLE_MESSAGE) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise RuntimeFault("CONFLICT", CONFLICT_MESSAGE) from exc
            raise RuntimeFault("INTERNAL", "GPU lock could not be acquired") from exc
        self._fd = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> HostLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
