"""Observer parsing: the real ``nvidia-smi`` path is exercised through fakes."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta

from studio.runtime import nvml
from studio.runtime.nvml import FakeGpuObserver, NvidiaSmiObserver


class _Completed:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = ""


def test_fake_observer_records_calls() -> None:
    observer = FakeGpuObserver(total_mib=8192, free_mib=4096, temperature_c=61, compute_pids=(7,))

    sample = observer.sample()

    assert observer.calls == 1
    assert observer.samples == [sample]
    assert sample is not None
    assert sample.total_mib == 8192
    assert sample.compute_pids == frozenset({7})


def test_fake_observer_injects_failures() -> None:
    observer = FakeGpuObserver()
    observer.fail(2)

    assert observer.sample() is None
    assert observer.sample() is None
    assert observer.sample() is not None
    assert observer.calls == 3


def test_fake_observer_can_reconfigure() -> None:
    observer = FakeGpuObserver()
    observer.configure(total_mib=1024, free_mib=0, temperature_c=91, compute_pids=[42])

    sample = observer.sample()
    assert sample is not None
    assert (sample.total_mib, sample.free_mib, sample.temperature_c) == (1024, 0, 91)
    assert sample.compute_pids == frozenset({42})

    observer.remove_compute_pid(42)
    assert observer.sample().compute_pids == frozenset()  # type: ignore[union-attr]


def test_nvidia_smi_uses_fixed_argv(monkeypatch) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if "query-gpu" in argv[1]:
            return _Completed("GPU-1, 24576, 20000, 61\n")
        return _Completed("GPU-1, 4242\nGPU-2, 9999\n")

    monkeypatch.setattr(nvml.subprocess, "run", fake_run)

    sample = NvidiaSmiObserver("GPU-1").sample()

    assert sample is not None
    assert (sample.total_mib, sample.free_mib, sample.temperature_c) == (24576, 20000, 61)
    assert sample.compute_pids == frozenset({4242})
    assert sample.graphics_pids == frozenset()
    assert sample.observed_at is not None
    for argv, kwargs in calls:
        assert argv[0] == "nvidia-smi"
        assert all(isinstance(part, str) for part in argv)
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == nvml.SMI_TIMEOUT_SECONDS


def test_nvidia_smi_parses_unavailable_temperature(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        if "query-gpu" in argv[1]:
            return _Completed("GPU-1, 24576, 20000, [N/A]\n")
        return _Completed("")

    monkeypatch.setattr(nvml.subprocess, "run", fake_run)

    sample = NvidiaSmiObserver("GPU-1").sample()
    assert sample is not None
    assert sample.temperature_c is None


def test_nvidia_smi_failure_is_reported_as_missing(monkeypatch) -> None:
    def failing(argv, **kwargs):
        return _Completed("", returncode=9)

    monkeypatch.setattr(nvml.subprocess, "run", failing)
    assert NvidiaSmiObserver("GPU-1").sample() is None

    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 2)

    monkeypatch.setattr(nvml.subprocess, "run", timeout)
    assert NvidiaSmiObserver("GPU-1").sample() is None

    def missing(argv, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    monkeypatch.setattr(nvml.subprocess, "run", missing)
    assert NvidiaSmiObserver("GPU-1").sample() is None


def test_nvidia_smi_unparsable_output_is_missing(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        return _Completed("garbage\n")

    monkeypatch.setattr(nvml.subprocess, "run", fake_run)
    assert NvidiaSmiObserver("GPU-1").sample() is None


def test_nvidia_smi_filters_by_uuid(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        if "query-gpu" in argv[1]:
            return _Completed("GPU-2, 24576, 100, 40\nGPU-1, 24576, 20000, 61\n")
        return _Completed("")

    monkeypatch.setattr(nvml.subprocess, "run", fake_run)

    sample = NvidiaSmiObserver("GPU-1").sample()
    assert sample is not None
    assert sample.free_mib == 20000


def test_fake_observer_can_report_an_old_sample() -> None:
    stamp = datetime(2026, 12, 14, tzinfo=UTC) - timedelta(seconds=30)
    observer = FakeGpuObserver(observed_at=stamp)

    sample = observer.sample()
    assert sample is not None
    assert sample.observed_at == stamp
