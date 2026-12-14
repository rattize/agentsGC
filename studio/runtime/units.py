"""Managed worker units.

A worker is only ever started and stopped through the operator-registered unit
that owns it.  Studio never signals a PID it did not start: a PID can be reused
by an unrelated process, and the GPU may be shared with a desktop session or a
standalone service.  ``KillMode=control-group`` in the unit file guarantees that
stopping the unit reclaims the whole process tree.

Evidence rules (CS-02):

* only the explicit ``inactive``/``failed`` state proves the unit is not running;
  ``deactivating``, ``unknown``, an empty answer or a failed query are *unknown*
  and raise :class:`UnitError` so the caller retries or quarantines;
* the cgroup is read **recursively** (children included), because a process can
  live in a nested scope of the unit's control group;
* a failed ``systemctl show`` is not an empty cgroup.

``SystemdUnitController`` is the real path and is not executed by the standard
test suite.  ``FakeUnitController`` records calls and can simulate a failing
stop, a leftover cgroup, a nested residual, an unreadable state and a start that
blocks or fails after activation.
"""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

CGROUP_ROOT = Path("/sys/fs/cgroup")
SYSTEMCTL_TIMEOUT_SECONDS = 30.0
KILL_TIMEOUT_SECONDS = 10.0
#: Bound on the recursive walk so a corrupt tree cannot hang the Runtime.
MAX_CGROUP_NODES = 4096

#: ``systemctl is-active`` answers that prove the unit has no processes left.
STOPPED_STATES = frozenset({"inactive", "failed"})
#: Answers that prove the unit (still) has a process tree.
RUNNING_STATES = frozenset({"active", "activating", "reloading"})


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
        #: Whether the unit was active when ``stop`` was entered (serialisation).
        self.stop_seen_active: list[bool] = []
        self.is_active_calls = 0
        self.cgroup_calls = 0
        self.start_failures = 0
        self.stop_failures = 0
        self.stay_active_after_stop = False
        self.leftover_pids: tuple[int, ...] = ()
        #: Nested-cgroup processes that survive a stop while the unit is inactive.
        self.leftover_child_pids: tuple[int, ...] = ()
        # -- evidence seams ---------------------------------------------
        #: Processes that live in a *nested* cgroup of the unit.
        self.child_pids: list[int] = []
        #: ``is_active`` raises (``deactivating``/``unknown`` on a real host).
        self.state_error = False
        #: ``cgroup_pids`` raises (an unreadable control group).
        self.cgroup_error = False
        #: ``start`` activates the unit and then raises (lost acknowledgement).
        self.start_fail_after_activation = False
        #: ``start`` blocks on this gate before activating (a hanging call).
        self.start_gate: threading.Event | None = None
        #: Set as soon as ``start`` is entered (test synchronisation).
        self.start_entered = threading.Event()
        #: ``stop`` blocks on this gate before doing anything.
        self.stop_gate: threading.Event | None = None

    # -- seams ----------------------------------------------------------
    def add_pids(self, *pids: int) -> None:
        self._pids.extend(int(pid) for pid in pids)

    def add_child_pids(self, *pids: int) -> None:
        self.child_pids.extend(int(pid) for pid in pids)

    def clear(self) -> None:
        """Operator recovery: unit stopped, cgroup empty, failures reset."""

        self._active = False
        self._pids = []
        self.child_pids = []
        self._main_pid = None
        self.stay_active_after_stop = False
        self.leftover_pids = ()
        self.leftover_child_pids = ()
        self.stop_failures = 0
        self.start_failures = 0
        self.start_fail_after_activation = False
        self.state_error = False
        self.cgroup_error = False
        self.start_gate = None
        self.stop_gate = None

    # -- protocol -------------------------------------------------------
    def start(self) -> None:
        self.start_calls += 1
        self.start_entered.set()
        if self.events is not None:
            self.events.append("unit.start")
        gate = self.start_gate
        if gate is not None:
            gate.wait(timeout=30.0)
        if self.start_failures > 0:
            self.start_failures -= 1
            raise UnitError("unit start failed")
        self._active = True
        if self.start_fail_after_activation:
            self.start_fail_after_activation = False
            raise UnitError("unit start acknowledgement lost")

    def stop(self, grace_seconds: float) -> None:
        self.stop_calls.append(float(grace_seconds))
        self.stop_seen_active.append(self._active)
        if self.events is not None:
            self.events.append("unit.stop")
        gate = self.stop_gate
        if gate is not None:
            gate.wait(timeout=30.0)
        if self.stop_failures > 0:
            self.stop_failures -= 1
            raise UnitError("unit stop failed")
        if self.stay_active_after_stop:
            self._pids = list(self.leftover_pids)
            return
        self._active = False
        self._pids = []
        self.child_pids = list(self.leftover_child_pids)
        self._main_pid = None

    def is_active(self) -> bool:
        self.is_active_calls += 1
        if self.state_error:
            raise UnitError("unit state could not be determined")
        return self._active

    def cgroup_pids(self) -> Sequence[int]:
        self.cgroup_calls += 1
        if self.cgroup_error:
            raise UnitError("unit cgroup could not be read")
        return tuple(self._pids) + tuple(self.child_pids)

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
        if state in STOPPED_STATES:
            return False
        if state in RUNNING_STATES:
            return True
        # ``deactivating`` (processes may still exist), ``unknown``, empty output,
        # a translated string or a unit that cannot be queried: never a clean stop.
        raise UnitError("unit state could not be determined")

    def _control_group(self) -> str | None:
        completed = self._run(
            [*self._base, "show", "--property=ControlGroup", "--value", self.name]
        )
        if completed.returncode != 0:
            # A failed query is unknown, not "no cgroup".
            raise UnitError("unit control group could not be queried")
        value = completed.stdout.strip()
        return value or None

    def cgroup_pids(self) -> Sequence[int]:
        group = self._control_group()
        if group is None:
            return ()
        return _read_cgroup_tree(CGROUP_ROOT / group.lstrip("/"))

    def main_pid(self) -> int | None:
        completed = self._run([*self._base, "show", "--property=MainPID", "--value", self.name])
        if completed.returncode != 0:
            return None
        value = completed.stdout.strip()
        if value.isdigit() and int(value) > 0:
            return int(value)
        return None


def _read_cgroup_tree(root: Path) -> tuple[int, ...]:
    """Read ``cgroup.procs`` of ``root`` and every nested cgroup below it."""

    if not root.exists():
        # systemd removes the control group when the unit stops: genuinely empty.
        return ()
    pids: list[int] = []
    stack = [root]
    visited = 0
    while stack:
        directory = stack.pop()
        visited += 1
        if visited > MAX_CGROUP_NODES:
            raise UnitError("unit control group tree is too large")
        try:
            text = (directory / "cgroup.procs").read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        except OSError as exc:  # pragma: no cover - permission problems on a real host
            raise UnitError("unit control group could not be read") from exc
        for line in text.splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
        try:
            children = [
                entry
                for entry in directory.iterdir()
                if entry.is_dir() and not entry.is_symlink()
            ]
        except FileNotFoundError:
            continue
        except OSError as exc:  # pragma: no cover - defensive on a real host
            raise UnitError("unit control group could not be listed") from exc
        stack.extend(children)
    return tuple(pids)
