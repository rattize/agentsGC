"""Test-only isolated worker and its supervisor (CS-17).

The production adapters stay in-process; this module proves the *process
boundary* the Runtime relies on for a native worker without changing the frozen
Adapter protocol:

* newline-delimited JSON on stdout (``start``/``progress``/``result``/``error``),
  every message carrying the fence, with a 64 KiB line cap;
* the supervisor only ever signals the child it started (never a PID taken from
  a plan, a log or NVML), maps an unexpected exit to ``WorkerCrash`` and reports
  whether a stop was *terminated* or *killed* after the bounded wait.

Run as a script by the tests::

    python tests/runtime/fixture_worker.py --mode crash --fence fence-1

The worker never touches the network, the GPU or another process.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

PROTOCOL_LINE_LIMIT = 64 * 1024
MESSAGE_TYPES = frozenset({"start", "progress", "result", "error"})
MODES = (
    "ok",
    "error",
    "crash",
    "segfault",
    "ignore-term",
    "hang",
    "oversized",
    "noisy",
)
WORKER_PATH = Path(__file__).with_name("fixture_worker.py")


# ----------------------------------------------------------------------
# child side
# ----------------------------------------------------------------------
def _emit(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _ignore_term() -> None:
    signal.signal(signal.SIGTERM, lambda *_: None)


def _no_core_dump() -> None:
    with contextlib.suppress(Exception):  # pragma: no cover - platform dependent
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Creation Studio fixture worker")
    parser.add_argument("--mode", choices=MODES, default="ok")
    parser.add_argument("--fence", default="fence-fixture")
    parser.add_argument("--stderr-bytes", type=int, default=0)
    args = parser.parse_args(argv)
    fence = args.fence

    if args.stderr_bytes:
        sys.stderr.write("x" * args.stderr_bytes)
        sys.stderr.flush()

    if args.mode == "oversized":
        # One line above the supervisor's cap: the reader must refuse it.
        sys.stdout.write("{" + "x" * (PROTOCOL_LINE_LIMIT + 1024) + "}\n")
        sys.stdout.flush()
        return 0

    if args.mode == "ignore-term":
        _ignore_term()

    _emit({"type": "start", "fence": fence, "pid": os.getpid()})

    if args.mode == "error":
        _emit({"type": "error", "fence": fence, "code": "UPSTREAM_ERROR"})
        return 0

    if args.mode == "crash":
        _emit({"type": "progress", "fence": fence, "percent": 10.0})
        return 1

    if args.mode == "segfault":
        _no_core_dump()
        os.kill(os.getpid(), signal.SIGSEGV)
        return 1  # pragma: no cover - the signal wins

    if args.mode in {"hang", "ignore-term"}:
        while True:
            try:
                signal.pause()
            except AttributeError:  # pragma: no cover - non-POSIX
                import time

                time.sleep(1)

    _emit({"type": "progress", "fence": fence, "percent": 50.0})
    _emit({"type": "result", "fence": fence, "artifacts": [], "seed": 7})
    return 0


# ----------------------------------------------------------------------
# supervisor side
# ----------------------------------------------------------------------
class WorkerProtocolError(RuntimeError):
    """The child broke the framing contract; its output cannot be trusted."""


class WorkerCrash(RuntimeError):
    """The child exited unexpectedly (mapped to ``WORKER_CRASH``)."""

    #: The public Runtime error code a crashed worker maps to.
    code = "WORKER_CRASH"

    def __init__(self, returncode: int | None) -> None:
        super().__init__(f"worker exited with {returncode}")
        self.returncode = returncode


@dataclass(frozen=True)
class StopResult:
    #: ``exited`` (already gone), ``terminated`` (SIGTERM) or ``killed``.
    outcome: str
    returncode: int | None

    @property
    def confirmed(self) -> bool:
        """A cooperative stop is confirmed; a forced kill is not."""

        return self.outcome in {"exited", "terminated"}


class FixtureWorkerSupervisor:
    """Spawns one fixture worker and never signals anything else."""

    def __init__(
        self,
        *,
        mode: str = "ok",
        fence: str = "fence-fixture",
        python: str | None = None,
        limit: int = PROTOCOL_LINE_LIMIT,
        grace: float = 0.5,
    ) -> None:
        self.mode = mode
        self.fence = fence
        self.python = python or sys.executable
        self.limit = limit
        self.grace = grace
        self.process: asyncio.subprocess.Process | None = None

    # -- lifecycle ------------------------------------------------------
    async def spawn(self) -> None:
        self.process = await asyncio.create_subprocess_exec(
            self.python,
            str(WORKER_PATH),
            "--mode",
            self.mode,
            "--fence",
            self.fence,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self.limit,
        )

    async def start(self) -> dict[str, Any]:
        await self.spawn()
        message = await self.read()
        if message.get("type") != "start":
            raise WorkerProtocolError("worker did not start with a start message")
        if message.get("fence") != self.fence:
            raise WorkerProtocolError("worker reported a foreign fence")
        return message

    @property
    def pid(self) -> int:
        assert self.process is not None
        return int(self.process.pid)

    async def read(self) -> dict[str, Any]:
        assert self.process is not None and self.process.stdout is not None
        try:
            line = await self.process.stdout.readline()
        except (ValueError, asyncio.LimitOverrunError) as exc:
            raise WorkerProtocolError("worker line exceeds the cap") from exc
        if not line:
            raise WorkerProtocolError("worker closed its output stream")
        if len(line) > self.limit or not line.endswith(b"\n"):
            raise WorkerProtocolError("worker line exceeds the cap")
        try:
            message = json.loads(line)
        except ValueError as exc:
            raise WorkerProtocolError("worker sent invalid JSON") from exc
        if not isinstance(message, dict) or message.get("type") not in MESSAGE_TYPES:
            raise WorkerProtocolError("worker sent an unknown message")
        if message.get("fence") != self.fence:
            raise WorkerProtocolError("worker reported a foreign fence")
        return message

    async def run(self) -> list[dict[str, Any]]:
        """Read up to ``result``/``error`` and map an abnormal exit."""

        messages = [await self.start()]
        while True:
            try:
                message = await self.read()
            except WorkerProtocolError:
                returncode = await self.wait()
                raise WorkerCrash(returncode) from None
            messages.append(message)
            if message["type"] in {"result", "error"}:
                returncode = await self.wait()
                if returncode != 0:
                    raise WorkerCrash(returncode)
                return messages

    async def wait(self) -> int:
        assert self.process is not None
        return await self.process.wait()

    async def stop(self) -> StopResult:
        """TERM the child we started, then KILL it after the bounded wait."""

        if self.process is None:
            return StopResult("exited", None)
        if self.process.returncode is not None:
            return StopResult("exited", self.process.returncode)
        # ``send_signal`` targets this child only; no PID is ever reused here.
        try:
            self.process.send_signal(signal.SIGTERM)
        except ProcessLookupError:  # pragma: no cover - already gone
            return StopResult("exited", await self.process.wait())
        try:
            returncode = await asyncio.wait_for(self.process.wait(), timeout=self.grace)
            return StopResult("terminated", returncode)
        except TimeoutError:
            self.process.kill()
            returncode = await self.process.wait()
            return StopResult("killed", returncode)

    async def close(self) -> StopResult:
        result = await self.stop()
        await self._drain()
        return result

    async def _drain(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        with contextlib.suppress(Exception):  # pragma: no cover - defensive
            await asyncio.wait_for(process.stderr.read(), timeout=1.0)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


def pid_exists(pid: int) -> bool:
    """True when ``pid`` is still a live (or zombie) process."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - another user's process
        return True
    return True


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
