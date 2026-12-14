"""Managed worker units.

A worker is only ever started and stopped through the operator-registered unit
that owns it.  Studio never signals a PID it did not start: a PID can be reused
by an unrelated process, and the GPU may be shared with a desktop session or a
standalone service.  ``KillMode=control-group`` in the unit file guarantees that
stopping the unit reclaims the whole process tree.

``SystemdUnitController`` is the real path and is not executed by the standard
test suite.  ``FakeUnitController`` records calls and can simulate a failing
stop, a leftover cgroup and stale PIDs.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

CGROUP_ROOT = Path("/sys/fs/cgroup")
SYSTEMCTL_TIMEOUT_SECONDS = 30.0
KILL_TIMEOUT_SECONDS = 10.0


class UnitError(RuntimeError):
    """A unit query failed; the caller must treat the worker as unverified."""


class UnitController(Protocol):
    name: str

    def start(self) -> None: ...

    def stop(self, grace_seconds: float) -> None: ...

    def is_active(self) -> bool: ...

    def cgroup_pids(self) -> Sequence[int]: ...

    def main_pid(self) -> int | None: ...


class NullUnitController:
    """Used when no managed unit is configured (fake profiles)."""

    name = ""

    def start(self) -> None:
        return None

    def stop(self, grace_seconds: float) -> None:
        return None

    def is_active(self) -> bool:
        return False

    def cgroup_pids(self) -> Sequence[int]:
        return ()

    def main_pid(self) -> int | None:
        return None


class FakeUnitController:
    """In-memory unit for tests; every call is recorded."""

    def __init__(
        self,
        name: str = "creation-gpu-worker",
        *,
        active: bool = False,
        pids: Sequence[int] = (),
        main_pid: int | None = None,
        events: list[str] | None = None,
    ) -> None:
        self.name = name
        self._active = active
        self._pids = list(pids)
        self._main_pid = main_pid
        self.events = events
        self.start_calls = 0
        self.stop_calls: list[float] = []
        self.is_active_calls = 0
        self.cgroup_calls = 0
        self.start_failures = 0
        self.stop_failures = 0
        self.stay_active_after_stop = False
        self.leftover_pids: tuple[int, ...] = ()

    # -- seams ----------------------------------------------------------
    def add_pids(self, *pids: int) -> None:
        self._pids.extend(int(pid) for pid in pids)

    def clear(self) -> None:
        """Operator recovery: unit stopped, cgroup empty, failures reset."""

        self._active = False
        self._pids = []
        self._main_pid = None
        self.stay_active_after_stop = False
        self.leftover_pids = ()
        self.stop_failures = 0
        self.start_failures = 0

    # -- protocol -------------------------------------------------------
    def start(self) -> None:
        self.start_calls += 1
        if self.events is not None:
            self.events.append("unit.start")
        if self.start_failures > 0:
            self.start_failures -= 1
            raise UnitError("unit start failed")
        self._active = True

    def stop(self, grace_seconds: float) -> None:
        self.stop_calls.append(float(grace_seconds))
        if self.events is not None:
            self.events.append("unit.stop")
        if self.stop_failures > 0:
            self.stop_failures -= 1
            raise UnitError("unit stop failed")
        if self.stay_active_after_stop:
            self._pids = list(self.leftover_pids)
            return
        self._active = False
        self._pids = []
        self._main_pid = None

    def is_active(self) -> bool:
        self.is_active_calls += 1
        return self._active

    def cgroup_pids(self) -> Sequence[int]:
        self.cgroup_calls += 1
        return tuple(self._pids)

    def main_pid(self) -> int | None:
        return self._main_pid


class SystemdUnitController:
    """Fixed-argv ``systemctl`` driver for one operator-registered unit."""

    def __init__(self, name: str, *, scope: str = "user") -> None:
        if not name or not name.replace("-", "").replace("_", "").replace(".", "").isalnum():
            raise UnitError("unit name is not an immutable identifier")
        self.name = name
        self.scope = scope
        self._base = ["systemctl", "--user"] if scope == "user" else ["systemctl"]

    def _run(
        self, argv: list[str], *, timeout: float = SYSTEMCTL_TIMEOUT_SECONDS
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
        )

    def start(self) -> None:
        completed = self._run([*self._base, "start", self.name])
        if completed.returncode != 0:
            raise UnitError("unit could not be started")

    def stop(self, grace_seconds: float) -> None:
        """Stop the whole control group, escalating from TERM to KILL."""

        timeout = max(1.0, float(grace_seconds))
        try:
            completed = self._run([*self._base, "stop", self.name], timeout=timeout)
        except subprocess.TimeoutExpired:
            completed = None
        if completed is not None and completed.returncode == 0:
            return
        # ``systemctl kill`` targets the unit's control group, never a raw PID.
        try:
            self._run(
                [*self._base, "kill", "--signal=SIGKILL", self.name],
                timeout=KILL_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise UnitError("unit could not be killed") from None
        completed = self._run([*self._base, "stop", self.name], timeout=KILL_TIMEOUT_SECONDS)
        if completed.returncode != 0:
            raise UnitError("unit could not be stopped")

    def is_active(self) -> bool:
        completed = self._run([*self._base, "is-active", self.name])
        state = completed.stdout.strip()
        if state == "active":
            return True
        if state in {"inactive", "failed", "unknown", "deactivating"}:
            return False
        # Anything else (empty output, a translated string, a unit that cannot
        # be queried) must not be mistaken for a clean stop.
        raise UnitError("unit state could not be determined")

    def _control_group(self) -> str | None:
        completed = self._run(
            [*self._base, "show", "--property=ControlGroup", "--value", self.name]
        )
        value = completed.stdout.strip()
        return value or None

    def cgroup_pids(self) -> Sequence[int]:
        group = self._control_group()
        if group is None:
            return ()
        path = CGROUP_ROOT / group.lstrip("/") / "cgroup.procs"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ()
        except OSError as exc:  # pragma: no cover - permission problems on a real host
            raise UnitError("unit cgroup could not be read") from exc
        pids: list[int] = []
        for line in text.splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
        return tuple(pids)

    def main_pid(self) -> int | None:
        completed = self._run([*self._base, "show", "--property=MainPID", "--value", self.name])
        value = completed.stdout.strip()
        if value.isdigit() and int(value) > 0:
            return int(value)
        return None
