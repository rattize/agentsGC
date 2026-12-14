"""Managed units: the fake records calls, the real one builds fixed argv."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from studio.runtime import units
from studio.runtime.units import (
    FakeUnitController,
    NullUnitController,
    SystemdUnitController,
    UnitError,
)


def test_fake_unit_records_lifecycle() -> None:
    unit = FakeUnitController("worker", active=True, pids=[10, 11], main_pid=10)
    assert unit.is_active() is True
    assert unit.cgroup_pids() == (10, 11)
    assert unit.main_pid() == 10

    unit.stop(15)
    assert unit.stop_calls == [15.0]
    assert unit.is_active() is False
    assert unit.cgroup_pids() == ()

    unit.start()
    assert unit.start_calls == 1
    assert unit.is_active() is True


def test_fake_unit_can_leave_a_leftover_cgroup() -> None:
    unit = FakeUnitController("worker", active=True, pids=[10])
    unit.stay_active_after_stop = True
    unit.leftover_pids = (10, 12)

    unit.stop(15)

    assert unit.is_active() is True
    assert unit.cgroup_pids() == (10, 12)


def test_fake_unit_operator_recovery_clears_everything() -> None:
    unit = FakeUnitController("worker", active=True, pids=[10])
    unit.stop_failures = 2
    unit.stay_active_after_stop = True

    unit.clear()

    assert unit.is_active() is False
    assert unit.cgroup_pids() == ()
    assert unit.stop_failures == 0
    unit.stop(15)  # does not raise any more


def test_null_unit_is_inert() -> None:
    unit = NullUnitController()
    unit.start()
    unit.stop(1)
    assert unit.is_active() is False
    assert unit.cgroup_pids() == ()
    assert unit.main_pid() is None


@pytest.mark.parametrize("name", ["", "worker; rm -rf /", "worker/../etc", "worker name"])
def test_systemd_unit_rejects_unsafe_names(name: str) -> None:
    with pytest.raises(UnitError):
        SystemdUnitController(name)


def test_systemd_unit_start_and_stop_use_fixed_argv(monkeypatch) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    controller = SystemdUnitController("creation-gpu-worker")
    controller.start()
    controller.stop(15)

    assert calls[0][0] == ["systemctl", "--user", "start", "creation-gpu-worker"]
    assert calls[1][0] == ["systemctl", "--user", "stop", "creation-gpu-worker"]
    assert calls[1][1]["timeout"] == 15.0
    for argv, kwargs in calls:
        assert kwargs["shell"] is False
        assert all(isinstance(part, str) for part in argv)


def test_systemd_unit_escalates_to_a_control_group_kill(monkeypatch) -> None:
    calls: list[list[str]] = []
    stops = 0

    def fake_run(argv, **kwargs):
        nonlocal stops
        calls.append(argv)
        if argv[2] == "stop":
            stops += 1
            if stops == 1:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    SystemdUnitController("creation-gpu-worker").stop(2)

    assert calls[1] == [
        "systemctl",
        "--user",
        "kill",
        "--signal=SIGKILL",
        "creation-gpu-worker",
    ]
    assert calls[2] == ["systemctl", "--user", "stop", "creation-gpu-worker"]


def test_systemd_unit_reports_active_and_pids(monkeypatch, tmp_path: Path) -> None:
    cgroup = tmp_path / "user.slice" / "worker.service"
    cgroup.mkdir(parents=True)
    (cgroup / "cgroup.procs").write_text("101\n102\n", encoding="utf-8")
    monkeypatch.setattr(units, "CGROUP_ROOT", tmp_path)

    def fake_run(argv, **kwargs):
        if argv[2] == "is-active":
            return subprocess.CompletedProcess(argv, 0, stdout="active\n", stderr="")
        if argv[2] == "show" and "ControlGroup" in argv[3]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="/user.slice/worker.service\n", stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="42\n", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    controller = SystemdUnitController("worker.service")
    assert controller.is_active() is True
    assert controller.cgroup_pids() == (101, 102)
    assert controller.main_pid() == 42


def test_systemd_unit_without_cgroup_reports_no_pids(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        if argv[2] == "is-active":
            return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    controller = SystemdUnitController("worker.service")
    assert controller.is_active() is False
    assert controller.cgroup_pids() == ()
    assert controller.main_pid() is None


def test_systemd_unit_unknown_state_is_not_clean(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    with pytest.raises(UnitError):
        SystemdUnitController("worker.service").is_active()


@pytest.mark.parametrize("state", ["deactivating", "unknown", "maintenance", "refreshing"])
def test_systemd_unit_non_inactive_state_is_not_proof(monkeypatch, state: str) -> None:
    """CS-02: only an explicit ``inactive``/``failed`` answer proves a stop."""

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=state + "\n", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    with pytest.raises(UnitError):
        SystemdUnitController("worker.service").is_active()


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_systemd_unit_stopped_states_are_confirmed(monkeypatch, state: str) -> None:
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=state + "\n", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    assert SystemdUnitController("worker.service").is_active() is False


def test_systemd_unit_failed_control_group_query_is_not_empty(monkeypatch) -> None:
    """CS-02: a failed ``systemctl show`` must not look like an empty cgroup."""

    def fake_run(argv, **kwargs):
        if argv[2] == "show":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="failed")
        return subprocess.CompletedProcess(argv, 0, stdout="inactive\n", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    with pytest.raises(UnitError):
        SystemdUnitController("worker.service").cgroup_pids()


def test_systemd_unit_reads_nested_cgroups(monkeypatch, tmp_path: Path) -> None:
    """CS-02: a process in a nested scope still belongs to the unit."""

    root = tmp_path / "user.slice" / "worker.service"
    child = root / "payload" / "nested.scope"
    child.mkdir(parents=True)
    (root / "cgroup.procs").write_text("101\n", encoding="utf-8")
    (child / "cgroup.procs").write_text("202\n", encoding="utf-8")
    monkeypatch.setattr(units, "CGROUP_ROOT", tmp_path)

    def fake_run(argv, **kwargs):
        if argv[2] == "show":
            return subprocess.CompletedProcess(
                argv, 0, stdout="/user.slice/worker.service\n", stderr=""
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    assert sorted(SystemdUnitController("worker.service").cgroup_pids()) == [101, 202]


def test_systemd_unit_unreadable_cgroup_is_unknown(monkeypatch, tmp_path: Path) -> None:
    # A control group that exists but cannot be read as a directory is unknown.
    root = tmp_path / "user.slice" / "worker.service"
    root.parent.mkdir(parents=True)
    root.write_text("not a cgroup", encoding="utf-8")
    monkeypatch.setattr(units, "CGROUP_ROOT", tmp_path)

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 0, stdout="/user.slice/worker.service\n", stderr=""
        )

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    with pytest.raises(UnitError):
        SystemdUnitController("worker.service").cgroup_pids()


def test_systemd_unit_raises_when_start_fails(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="failed")

    monkeypatch.setattr(units.subprocess, "run", fake_run)

    with pytest.raises(UnitError):
        SystemdUnitController("worker.service").start()
