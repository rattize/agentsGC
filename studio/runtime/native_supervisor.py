"""Linux supervisor for one native worker tree, executed in its own session.

The Core creates a lease before launch. Only this process can mark it reaped,
after waitpid reports that it has no children left. As a child subreaper it
adopts orphaned descendants, including those that leave the worker's session.
The Core's control pipe closes on SIGKILL as well as on an orderly abort.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import resource
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36


def _reap(leader: subprocess.Popen[bytes]) -> None:
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    while True:
        # These are our own unreaped children. Their PIDs cannot be reused
        # between this read and the signal because only this process reaps them.
        for child in children.read_bytes().split():
            try:
                os.kill(int(child), signal.SIGKILL)
            except ProcessLookupError:
                pass
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                break
            if pid == leader.pid:
                leader.returncode = os.waitstatus_to_exitcode(status)
        time.sleep(0.01)


def _await_grant(control: int) -> bool:
    """Wait for Core's launch permission byte; EOF means permission was denied."""
    while True:
        try:
            ready, _, _ = select.select([control], [], [], 0.05)
        except InterruptedError:
            continue
        if not ready:
            continue
        try:
            data = os.read(control, 1)
        except OSError:
            return False
        return data == b"L"


def _supervise(
    control: int, quota: int, inherited: tuple[int, ...], argv: list[str]
) -> int:
    if ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError("Could not establish native worker ownership")
    resource.setrlimit(resource.RLIMIT_FSIZE, (quota, quota))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if not _await_grant(control):
        # Core stopped before granting permission: never start a worker.
        return -signal.SIGKILL
    try:
        if select.select([control], [], [], 0)[0]:
            return -signal.SIGKILL
        worker = subprocess.Popen(argv, pass_fds=inherited)
    except OSError:
        # Popen reports exec errors after reaping the failed child.
        return 127
    finally:
        # The worker got its own copies. The supervisor must never hold open
        # the stdio or artifact pipes that Core drains.
        for descriptor in {0, 1, 2, *inherited}:
            try:
                os.close(descriptor)
            except OSError:
                pass
    try:
        while worker.poll() is None:
            if select.select([control], [], [], 0.02)[0]:
                break
    finally:
        _reap(worker)
    assert worker.returncode is not None
    return worker.returncode


def main() -> None:
    control, raw_lease, quota, inherited_count = sys.argv[1:5]
    lease = Path(raw_lease)
    proof = os.open(lease / ".active", os.O_RDONLY | os.O_NOFOLLOW)
    fcntl.flock(proof, fcntl.LOCK_EX)
    start = 5 + int(inherited_count)
    code = _supervise(
        int(control), int(quota), tuple(map(int, sys.argv[5:start])), sys.argv[start:]
    )
    # Atomic evidence for a successor, including when Core died during launch
    # or denied permission before starting the worker.  The kernel releases
    # the proof lock when the supervisor exits.
    try:
        (lease / ".active").rename(lease / ".reaped")
    except FileNotFoundError:
        pass
    if code < 0:
        signum = -code
        if signum not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    os._exit(code)


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        # Keep the lease unverified if the supervisor itself cannot confirm
        # recovery. Raw exceptions could contain private paths or arguments.
        os._exit(125)
