"""GPU observation (NVML through ``nvidia-smi``).

``pynvml`` is deliberately not a dependency of the control plane.  The real
observer shells out to ``nvidia-smi`` with a fixed argv and a two second
timeout; anything unexpected (missing binary, driver error, unparsable output)
is reported as ``None`` so the Runtime can count failures and go ``OFFLINE``.

The fake observer is what the standard test suite exercises: it records every
call and lets a test inject missing samples, failures, old timestamps and
foreign compute PIDs without touching a GPU.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

SMI_TIMEOUT_SECONDS = 2.0
GPU_QUERY = "uuid,memory.total,memory.free,temperature.gpu"
COMPUTE_QUERY = "gpu_uuid,pid"


@dataclass(frozen=True)
class Sample:
    """One immutable observation of the GPU.

    ``compute_pids is None`` means the compute query failed: it is *not* an
    empty result and must never be used as proof that no compute context exists.
    ``temperature_c is None`` likewise means "unknown", not "cool".  The default
    for ``compute_pids`` is ``None`` so a partially built sample fails closed.
    """

    total_mib: int
    free_mib: int
    temperature_c: int | None = None
    compute_pids: frozenset[int] | None = None
    graphics_pids: frozenset[int] = frozenset()
    observed_at: datetime | None = None

    @property
    def compute_known(self) -> bool:
        return self.compute_pids is not None

    @property
    def temperature_known(self) -> bool:
        return self.temperature_c is not None

    @property
    def complete(self) -> bool:
        """A successful sample with every piece of evidence the Runtime needs."""

        return self.compute_known and self.temperature_known


class GpuObserver(Protocol):
    def sample(self) -> Sample | None: ...


def _parse_int(value: str) -> int | None:
    text = value.strip()
    if not text or text in {"[N/A]", "N/A", "Not Supported"}:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


class FakeGpuObserver:
    """Settable observer for tests and the ``fake`` runtime mode."""

    def __init__(
        self,
        *,
        total_mib: int | None = 24576,
        free_mib: int | None = 24000,
        temperature_c: int | None = 50,
        compute_pids: tuple[int, ...] = (),
        graphics_pids: tuple[int, ...] = (),
        observed_at: datetime | None = None,
    ) -> None:
        self._total_mib = total_mib
        self._free_mib = free_mib
        self._temperature_c = temperature_c
        self._compute_pids = tuple(compute_pids)
        self._graphics_pids = tuple(graphics_pids)
        self._observed_at = observed_at
        self.calls = 0
        self.samples: list[Sample] = []
        self._failures = 0
        self._compute_failures = 0
        self._temperature_failures = 0

    # -- test seams -----------------------------------------------------
    def configure(self, **values: object) -> None:
        """Update any of ``total_mib``/``free_mib``/``temperature_c``/pids."""

        for key, value in values.items():
            if key == "compute_pids":
                self._compute_pids = tuple(int(pid) for pid in value)  # type: ignore[arg-type]
            elif key == "graphics_pids":
                self._graphics_pids = tuple(int(pid) for pid in value)  # type: ignore[arg-type]
            elif key == "observed_at":
                self._observed_at = value  # type: ignore[assignment]
            elif key in {"total_mib", "free_mib", "temperature_c"}:
                setattr(self, f"_{key}", value)
            else:  # pragma: no cover - guards typos in tests
                raise KeyError(key)

    def fail(self, count: int = 1) -> None:
        """The next ``count`` samples report a failure (``None``)."""

        self._failures += max(0, count)

    def fail_compute(self, count: int = 1) -> None:
        """The next ``count`` samples cannot report the compute process list."""

        self._compute_failures += max(0, count)

    def fail_temperature(self, count: int = 1) -> None:
        """The next ``count`` samples cannot report the temperature."""

        self._temperature_failures += max(0, count)

    def clear_failures(self) -> None:
        self._failures = 0
        self._compute_failures = 0
        self._temperature_failures = 0

    def add_compute_pid(self, pid: int) -> None:
        self._compute_pids = (*self._compute_pids, pid)

    def remove_compute_pid(self, pid: int) -> None:
        self._compute_pids = tuple(value for value in self._compute_pids if value != pid)

    # -- protocol -------------------------------------------------------
    def sample(self) -> Sample | None:
        self.calls += 1
        if self._failures > 0:
            self._failures -= 1
            return None
        if self._total_mib is None or self._free_mib is None:
            return None
        compute: frozenset[int] | None
        if self._compute_failures > 0:
            self._compute_failures -= 1
            compute = None
        else:
            compute = frozenset(self._compute_pids)
        temperature = self._temperature_c
        if self._temperature_failures > 0:
            self._temperature_failures -= 1
            temperature = None
        observation = Sample(
            total_mib=int(self._total_mib),
            free_mib=int(self._free_mib),
            temperature_c=None if temperature is None else int(temperature),
            compute_pids=compute,
            graphics_pids=frozenset(self._graphics_pids),
            observed_at=self._observed_at,
        )
        self.samples.append(observation)
        return observation


class NvidiaSmiObserver:
    """Real observer: fixed argv ``nvidia-smi`` calls, two second timeout.

    Never executed by the standard test suite (see ``tests/runtime``).  The
    process list is filtered by GPU UUID so a multi-GPU host only reports the
    device Studio owns.
    """

    def __init__(self, device_uuid: str | None, *, timeout: float = SMI_TIMEOUT_SECONDS) -> None:
        self.device_uuid = device_uuid
        self.timeout = timeout
        self.last_error: str | None = None

    def _run(self, argv: list[str]) -> str | None:
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.last_error = type(exc).__name__
            return None
        if completed.returncode != 0:
            self.last_error = f"exit {completed.returncode}"
            return None
        return completed.stdout

    def sample(self) -> Sample | None:
        output = self._run(
            [
                "nvidia-smi",
                f"--query-gpu={GPU_QUERY}",
                "--format=csv,noheader,nounits",
            ]
        )
        if output is None:
            return None
        total: int | None = None
        free: int | None = None
        temperature: int | None = None
        for line in output.splitlines():
            fields = [field.strip() for field in line.split(",")]
            if len(fields) < 4:
                continue
            uuid = fields[0]
            if self.device_uuid is not None and uuid != self.device_uuid:
                continue
            total = _parse_int(fields[1])
            free = _parse_int(fields[2])
            temperature = _parse_int(fields[3])
            break
        if total is None or free is None:
            return None
        compute = self._compute_pids()
        return Sample(
            total_mib=total,
            free_mib=max(0, free),
            temperature_c=temperature,
            compute_pids=compute,
            graphics_pids=frozenset(),
            observed_at=datetime.now(UTC),
        )

    def _compute_pids(self) -> frozenset[int] | None:
        """``None`` means the query failed; ``frozenset()`` means "no compute"."""

        output = self._run(
            [
                "nvidia-smi",
                f"--query-compute-apps={COMPUTE_QUERY}",
                "--format=csv,noheader,nounits",
            ]
        )
        if output is None:
            self.last_error = "compute query failed"
            return None
        pids: set[int] = set()
        for line in output.splitlines():
            fields = [field.strip() for field in line.split(",")]
            if len(fields) < 2:
                continue
            uuid, raw_pid = fields[0], fields[1]
            if self.device_uuid is not None and uuid != self.device_uuid:
                continue
            pid = _parse_int(raw_pid)
            if pid is not None:
                pids.add(pid)
        return frozenset(pids)


def with_timestamp(sample: Sample, observed_at: datetime) -> Sample:
    """Return ``sample`` stamped with ``observed_at`` when it has none."""

    if sample.observed_at is not None:
        return sample
    return replace(sample, observed_at=observed_at)
